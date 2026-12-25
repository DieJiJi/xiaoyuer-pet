# test_skills.py
"""
技能系统 Phase 2 测试套件：
- 技能目录加载器校验（合法加载、坏技能跳过并记日志）
- 三级权限门控与调度器（expression / read_only / sensitive 批准、拒绝、超时、无壳拒绝、冷却、超时、脱敏）
- 四个内置示例技能单元测试（open_app / tell_time / play_motion / system_info）
- 云端 META -> voice_service -> SkillDispatcher -> ShellWSServer 确认握手与菜单触发端到端测试
- 前端静态契约校验（技能子菜单、确认弹层、结果气泡、零 Electron API）

运行：python -m unittest -v test_skills
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import tempfile
import unittest
from typing import Any

import websockets

import shell_ws
import skill_runtime as sr
import voice_service as vs
from bridge_server import BridgeServer, Delta, Done
from test_voice import FakeASR, FakeBackend, FakeTTS, PopenRecorder, make_vad
from whitelist import AppWhitelist, ProcessRecord

HERE = os.path.dirname(os.path.abspath(__file__))
SKILLS_DIR = os.path.join(HERE, "skills")
WEB_DIR = os.path.join(HERE, "shell", "web")


def _write_skill(root: str, folder_name: str, manifest: Any, handler_code: str | None = None) -> str:
    folder = os.path.join(root, folder_name)
    os.makedirs(folder, exist_ok=True)
    if manifest is not None:
        mpath = os.path.join(folder, "skill.json")
        with open(mpath, "w", encoding="utf-8") as f:
            if isinstance(manifest, str):
                f.write(manifest)
            else:
                json.dump(manifest, f, ensure_ascii=False, indent=2)
    if handler_code is not None:
        with open(os.path.join(folder, "handler.py"), "w", encoding="utf-8") as f:
            f.write(handler_code)
    return folder


class FakeProcessController:
    """离线测试用进程控制器：完全模拟进程列表、优雅关闭窗口与强制终止，绝不触碰系统真实进程。"""

    def __init__(
        self,
        procs: list[ProcessRecord] | None = None,
        *,
        graceful_windows: int = 1,
        graceful_exits: bool = False,
        deny_pids: set[int] | None = None,
    ) -> None:
        self.procs: list[ProcessRecord] = list(procs or [])
        self.graceful_windows = graceful_windows
        self.graceful_exits = graceful_exits
        self.deny_pids: set[int] = set(deny_pids or ())
        self.graceful_calls: list[set[int]] = []
        self.terminate_calls: list[int] = []

    def list_processes(self) -> list[ProcessRecord]:
        return list(self.procs)

    def request_graceful_close(self, pids: set[int]) -> int:
        self.graceful_calls.append(set(pids))
        if self.graceful_exits:
            self.procs = [p for p in self.procs if p.pid not in pids]
        return self.graceful_windows

    def terminate_pid(self, pid: int) -> bool:
        self.terminate_calls.append(pid)
        if pid in self.deny_pids:
            return False
        self.procs = [p for p in self.procs if p.pid != pid]
        return True


class TestSkillLoader(unittest.TestCase):
    def test_loads_all_builtin_skills(self) -> None:
        reg = sr.SkillRegistry.from_directory(SKILLS_DIR)
        ids = {m.id for m in reg.list_manifests()}
        self.assertEqual(
            ids,
            {
                "open_app",
                "close_app",
                "focus_app",
                "minimize_app",
                "media_control",
                "tell_time",
                "play_motion",
                "system_info",
                "type_text",
            },
        )
        self.assertEqual(reg.get("open_app").manifest.tier, "sensitive")
        self.assertEqual(reg.get("close_app").manifest.tier, "sensitive")
        self.assertEqual(reg.get("type_text").manifest.tier, "sensitive")
        self.assertEqual(reg.get("focus_app").manifest.tier, "read_only")
        self.assertEqual(reg.get("minimize_app").manifest.tier, "read_only")
        self.assertEqual(reg.get("media_control").manifest.tier, "read_only")
        self.assertEqual(reg.get("tell_time").manifest.tier, "read_only")
        self.assertEqual(reg.get("play_motion").manifest.tier, "expression")
        self.assertEqual(reg.get("system_info").manifest.tier, "read_only")
        # 公开摘要不包含本地路径
        for pub in reg.list_public():
            self.assertNotIn("folder", pub)
            self.assertIn("trigger_phrases", pub)
            self.assertIn("tier", pub)

    def test_seed_builtin_skills_idempotent_and_safe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 模拟已有旧目录（含用户自定义修改）
            user_tell = os.path.join(tmp, "tell_time")
            os.makedirs(user_tell, exist_ok=True)
            custom_manifest = os.path.join(user_tell, "skill.json")
            with open(custom_manifest, "w", encoding="utf-8") as f:
                f.write('{"id":"tell_time","custom":true}')

            copied = sr.seed_builtin_skills(tmp, source_dir=SKILLS_DIR)
            self.assertTrue(any("close_app" in p for p in copied))
            self.assertTrue(os.path.isfile(os.path.join(tmp, "close_app", "skill.json")))
            self.assertTrue(os.path.isfile(os.path.join(tmp, "close_app", "handler.py")))
            # 绝不覆盖用户已有文件
            with open(custom_manifest, "r", encoding="utf-8") as f:
                self.assertIn('"custom":true', f.read())
            # 再次执行幂等（不再复制）
            second = sr.seed_builtin_skills(tmp, source_dir=SKILLS_DIR)
            self.assertEqual(second, [])

    def test_broken_skills_skipped_with_logs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 1. 合法技能
            _write_skill(
                tmp,
                "good_one",
                {
                    "id": "good_one",
                    "name": "正常技能",
                    "description": "正常测试",
                    "trigger_phrases": ["测试"],
                    "tier": "read_only",
                    "entry_type": "python",
                },
                "def run(args):\n    return {'ok': True, 'message': 'ok'}\n",
            )
            # 2. JSON 损坏
            _write_skill(tmp, "bad_json", "{not valid json", "def run(args): return 'x'\n")
            # 3. 非法 tier
            _write_skill(
                tmp,
                "bad_tier",
                {
                    "id": "bad_tier",
                    "name": "坏权限",
                    "description": "坏权限",
                    "trigger_phrases": ["坏"],
                    "tier": "root_admin",
                    "entry_type": "python",
                },
                "def run(args): return 'x'\n",
            )
            # 4. 非法 id（路径穿越）
            _write_skill(
                tmp,
                "bad_id",
                {
                    "id": "../escape",
                    "name": "穿越",
                    "description": "穿越",
                    "trigger_phrases": [],
                    "tier": "read_only",
                    "entry_type": "python",
                },
                "def run(args): return 'x'\n",
            )
            # 5. 缺少 handler.py
            _write_skill(
                tmp,
                "no_handler",
                {
                    "id": "no_handler",
                    "name": "缺处理器",
                    "description": "缺处理器",
                    "trigger_phrases": [],
                    "tier": "read_only",
                    "entry_type": "python",
                },
                None,
            )
            # 6. handler.py 语法错误
            _write_skill(
                tmp,
                "syntax_err",
                {
                    "id": "syntax_err",
                    "name": "语法错",
                    "description": "语法错",
                    "trigger_phrases": [],
                    "tier": "read_only",
                    "entry_type": "python",
                },
                "def run(args):\n    return (\n",
            )
            # 7. handler.py 缺少 run 函数
            _write_skill(
                tmp,
                "no_run_fn",
                {
                    "id": "no_run_fn",
                    "name": "缺run",
                    "description": "缺run",
                    "trigger_phrases": [],
                    "tier": "read_only",
                    "entry_type": "python",
                },
                "def helper(): return 1\n",
            )
            # 8. disabled 技能
            _write_skill(
                tmp,
                "disabled_one",
                {
                    "id": "disabled_one",
                    "name": "禁用技能",
                    "description": "禁用",
                    "trigger_phrases": [],
                    "tier": "read_only",
                    "entry_type": "python",
                    "enabled": False,
                },
                "def run(args): return 'x'\n",
            )

            with self.assertLogs("skills", level="WARNING") as cm:
                reg = sr.SkillRegistry.from_directory(tmp)

            self.assertEqual(reg.count, 1)
            self.assertIsNotNone(reg.get("good_one"))
            self.assertIn("bad_json", reg.skipped)
            self.assertIn("bad_tier", reg.skipped)
            self.assertIn("bad_id", reg.skipped)
            self.assertIn("no_handler", reg.skipped)
            self.assertIn("syntax_err", reg.skipped)
            self.assertIn("no_run_fn", reg.skipped)
            self.assertIn("disabled_one", reg.skipped)
            self.assertGreaterEqual(len(cm.output), 5)


class TestSkillDispatcherAndBuiltins(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.popen = PopenRecorder()
        self.wl = AppWhitelist.from_config(
            {
                "apps": {"记事本": r"C:\Windows\System32\notepad.exe"},
                "aliases": {"notepad": "记事本"},
                "cooldown_sec": 0.0,
            },
            popen=self.popen,
            check_exists=False,
        )
        self.motions: list[tuple[str | None, str | None]] = []
        self.registry = sr.SkillRegistry.from_directory(SKILLS_DIR)

    async def test_expression_auto_runs_without_confirm(self) -> None:
        confirm_called = False

        async def _confirm(req: dict[str, Any]) -> tuple[bool, str]:
            nonlocal confirm_called
            confirm_called = True
            return True, "ok"

        disp = sr.SkillDispatcher(
            self.registry,
            whitelist=self.wl,
            trigger_motion=lambda clip_id=None, state=None: self.motions.append((clip_id, state)),
            confirm_callback=_confirm,
        )
        res = await disp.dispatch("play_motion", {"clip_id": "emotion_happy_01"})
        self.assertTrue(res.ok)
        self.assertEqual(res.status, "ok")
        self.assertFalse(confirm_called)
        self.assertEqual(self.motions, [("emotion_happy_01", None)])

        # 非法 clip_id 被安全拒绝（先清冷却以便立即验证参数校验）
        disp._last_run.clear()
        bad = await disp.dispatch("play_motion", {"clip_id": "../evil.exe"})
        self.assertFalse(bad.ok)
        self.assertEqual(bad.status, "invalid_args")

    async def test_read_only_auto_runs_with_audit_log(self) -> None:
        disp = sr.SkillDispatcher(self.registry, whitelist=self.wl)
        with self.assertLogs("skills.audit", level="INFO") as cm:
            r_time = await disp.dispatch("tell_time", {})
            r_sys = await disp.dispatch("system_info", {})

        self.assertTrue(r_time.ok)
        self.assertIn("现在是", r_time.message)
        self.assertIn("time", r_time.data)

        self.assertTrue(r_sys.ok)
        self.assertIn("cpu_cores", r_sys.data)
        self.assertIn("battery", r_sys.data)
        # 确认不泄露用户名/主机名/环境变量/密钥字段
        for forbidden_key in ("username", "hostname", "env", "token", "config", "ip"):
            self.assertNotIn(forbidden_key, r_sys.data)

        self.assertEqual(len(disp.audit_entries), 2)
        self.assertEqual(len(cm.output), 2)

    async def test_sensitive_permission_gate_approve_deny_timeout_noshell(self) -> None:
        # 1. 无确认通道 -> 直接拒绝
        disp_no_shell = sr.SkillDispatcher(self.registry, whitelist=self.wl, confirm_callback=None)
        res_no = await disp_no_shell.dispatch("open_app", {"name": "记事本"})
        self.assertFalse(res_no.ok)
        self.assertEqual(res_no.status, "denied_no_shell")
        self.assertEqual(len(self.popen.calls), 0)

        # 2. 用户拒绝 -> 不执行
        async def _deny(_req: dict[str, Any]) -> tuple[bool, str]:
            return False, "denied_by_user"

        disp_deny = sr.SkillDispatcher(self.registry, whitelist=self.wl, confirm_callback=_deny)
        res_deny = await disp_deny.dispatch("open_app", {"name": "记事本"})
        self.assertFalse(res_deny.ok)
        self.assertEqual(res_deny.status, "denied_by_user")
        self.assertEqual(len(self.popen.calls), 0)

        # 3. 超时 -> 默认拒绝
        async def _hang(_req: dict[str, Any]) -> tuple[bool, str]:
            await asyncio.sleep(5.0)
            return True, "ok"

        disp_to = sr.SkillDispatcher(
            self.registry, whitelist=self.wl, confirm_callback=_hang, confirm_timeout_sec=1.0
        )
        # 覆盖 timeout 为极短以加速测试
        disp_to.confirm_timeout_sec = 0.05
        res_to = await disp_to.dispatch("open_app", {"name": "记事本"})
        self.assertFalse(res_to.ok)
        self.assertEqual(res_to.status, "denied_timeout")
        self.assertEqual(len(self.popen.calls), 0)

        # 4. 用户批准 -> 通过白名单安全执行且 shell=False
        async def _approve(_req: dict[str, Any]) -> tuple[bool, str]:
            return True, "ok"

        disp_ok = sr.SkillDispatcher(self.registry, whitelist=self.wl, confirm_callback=_approve)
        res_ok = await disp_ok.dispatch("open_app", {"name": "notepad"})
        self.assertTrue(res_ok.ok)
        self.assertEqual(res_ok.status, "ok")
        self.assertEqual(len(self.popen.calls), 1)
        argv, kwargs = self.popen.calls[0]
        self.assertEqual(argv, [r"C:\Windows\System32\notepad.exe"])
        self.assertIs(kwargs["shell"], False)

        # 5. 即使批准，不在白名单/危险程序仍被 whitelist.py 拦截
        disp_ok._last_run.clear()
        res_evil = await disp_ok.dispatch("open_app", {"name": "cmd.exe"})
        self.assertFalse(res_evil.ok)
        self.assertEqual(res_evil.status, "not_whitelisted")
        self.assertEqual(len(self.popen.calls), 1)

    async def test_cooldown_timeout_exception_and_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _write_skill(
                tmp,
                "secret_leak",
                {
                    "id": "secret_leak",
                    "name": "脱敏测试",
                    "description": "测试输出脱敏",
                    "trigger_phrases": [],
                    "tier": "read_only",
                    "entry_type": "python",
                    "cooldown_ms": 5000,
                },
                (
                    "def run(args):\n"
                    "    return {\n"
                    "        'ok': True,\n"
                    "        'message': 'key sk-1234567890abcdef Bearer secretTokenXYZ123',\n"
                    "        'data': {'api_key': 'topsecret', 'safe': 'ok'}\n"
                    "    }\n"
                ),
            )
            _write_skill(
                tmp,
                "crash_skill",
                {
                    "id": "crash_skill",
                    "name": "异常测试",
                    "description": "测试异常捕获",
                    "trigger_phrases": [],
                    "tier": "read_only",
                    "entry_type": "python",
                },
                "def run(args):\n    raise RuntimeError('boom')\n",
            )
            _write_skill(
                tmp,
                "slow_skill",
                {
                    "id": "slow_skill",
                    "name": "超时测试",
                    "description": "测试执行超时",
                    "trigger_phrases": [],
                    "tier": "read_only",
                    "entry_type": "python",
                    "timeout_ms": 120,
                },
                "import time\ndef run(args):\n    time.sleep(0.5)\n    return 'late'\n",
            )

            reg = sr.SkillRegistry.from_directory(tmp)
            now = [100.0]
            disp = sr.SkillDispatcher(reg, clock=lambda: now[0])

            r1 = await disp.dispatch("secret_leak", {})
            self.assertTrue(r1.ok)
            self.assertNotIn("sk-1234567890abcdef", r1.message)
            self.assertNotIn("secretTokenXYZ123", r1.message)
            self.assertEqual(r1.data["api_key"], "[REDACTED]")
            self.assertEqual(r1.data["safe"], "ok")

            # 冷却生效
            r_cd = await disp.dispatch("secret_leak", {})
            self.assertFalse(r_cd.ok)
            self.assertEqual(r_cd.status, "cooldown")

            # 异常优雅处理
            r_err = await disp.dispatch("crash_skill", {})
            self.assertFalse(r_err.ok)
            self.assertEqual(r_err.status, "execution_error")

            # 超时优雅处理
            r_to = await disp.dispatch("slow_skill", {})
            self.assertFalse(r_to.ok)
            self.assertEqual(r_to.status, "timeout")

    async def test_close_app_graceful_terminate_and_honesty(self) -> None:
        doubao_path = r"C:\Users\Demo\AppData\Local\Doubao\Doubao.exe"
        doubao_sub = r"C:\Users\Demo\AppData\Local\Doubao\app-1.0\Doubao.exe"
        now = [100.0]

        def _advance(sec: float) -> None:
            now[0] += max(0.0, sec)

        async def _approve(_req: dict[str, Any]) -> tuple[bool, str]:
            return True, "ok"

        # 1) 优雅关闭成功：发 WM_CLOSE 后进程退出，不调用 terminate_pid
        ctrl_graceful = FakeProcessController(
            [ProcessRecord(pid=4100, ppid=100, exe_name="Doubao.exe", exe_path=doubao_path)],
            graceful_windows=1,
            graceful_exits=True,
        )
        wl_g = AppWhitelist.from_config(
            {"apps": {"豆包": doubao_path}, "aliases": {"doubao": "豆包"}, "cooldown_sec": 0.0},
            popen=self.popen,
            check_exists=False,
            clock=lambda: now[0],
            sleep=_advance,
            process_controller=ctrl_graceful,
        )
        seen_summaries: list[str] = []

        async def _approve_capture(req: dict[str, Any]) -> tuple[bool, str]:
            seen_summaries.append(req["summary"])
            return True, "ok"

        disp_g = sr.SkillDispatcher(self.registry, whitelist=wl_g, confirm_callback=_approve_capture)
        res_g = await disp_g.dispatch("close_app", {"name": "doubao"})
        self.assertTrue(res_g.ok)
        self.assertEqual(res_g.status, "ok")
        self.assertEqual(res_g.data["method"], "graceful")
        self.assertEqual(len(ctrl_graceful.graceful_calls), 1)
        self.assertEqual(ctrl_graceful.terminate_calls, [])
        self.assertIn("关闭白名单应用：doubao", seen_summaries[0])

        # 2) 优雅关闭超时（托盘驻留后台）-> 终止整个进程树（子进程优先）
        ctrl_tree = FakeProcessController(
            [
                ProcessRecord(pid=5100, ppid=100, exe_name="Doubao.exe", exe_path=doubao_path),
                ProcessRecord(pid=5101, ppid=5100, exe_name="Doubao.exe", exe_path=doubao_sub),
                ProcessRecord(pid=5102, ppid=5101, exe_name="DoubaoHelper.exe", exe_path=r"C:\Users\Demo\AppData\Local\Doubao\DoubaoHelper.exe"),
                ProcessRecord(pid=9999, ppid=100, exe_name="other.exe", exe_path=r"C:\Other\other.exe"),
            ],
            graceful_windows=1,
            graceful_exits=False,
        )
        wl_t = AppWhitelist.from_config(
            {"apps": {"豆包": doubao_path}, "cooldown_sec": 0.0},
            popen=self.popen,
            check_exists=False,
            clock=lambda: now[0],
            sleep=_advance,
            process_controller=ctrl_tree,
        )
        disp_t = sr.SkillDispatcher(self.registry, whitelist=wl_t, confirm_callback=_approve)
        res_t = await disp_t.dispatch("close_app", {"name": "豆包", "graceful_timeout_sec": 0.3})
        self.assertTrue(res_t.ok)
        self.assertEqual(res_t.data["method"], "terminated")
        self.assertEqual(set(res_t.data["closed_pids"]), {5100, 5101, 5102})
        # 子进程先于父进程被终止，无关进程 9999 绝不被触碰
        self.assertEqual(ctrl_tree.terminate_calls, [5102, 5101, 5100])
        self.assertEqual([p.pid for p in ctrl_tree.procs], [9999])

        # 3) 应用未在运行 -> 诚实返回 ok=False, status="not_running"
        disp_t._last_run.clear()
        res_not_run = await disp_t.dispatch("close_app", {"name": "豆包"})
        self.assertFalse(res_not_run.ok)
        self.assertEqual(res_not_run.status, "not_running")
        self.assertIn("未在运行", res_not_run.message)
        self.assertTrue(bool(res_not_run.speak))

        # 4) 非白名单应用 -> 拒绝，绝不尝试关闭
        disp_t._last_run.clear()
        res_unlisted = await disp_t.dispatch("close_app", {"name": "cmd.exe"})
        self.assertFalse(res_unlisted.ok)
        self.assertEqual(res_unlisted.status, "not_whitelisted")

        # 5) 权限不足无法终止 -> 诚实报告 access_denied 与残留 PID
        ctrl_denied = FakeProcessController(
            [ProcessRecord(pid=6100, ppid=100, exe_name="Doubao.exe", exe_path=doubao_path)],
            graceful_windows=0,
            graceful_exits=False,
            deny_pids={6100},
        )
        wl_d = AppWhitelist.from_config(
            {"apps": {"豆包": doubao_path}, "cooldown_sec": 0.0},
            popen=self.popen,
            check_exists=False,
            clock=lambda: now[0],
            sleep=_advance,
            process_controller=ctrl_denied,
        )
        disp_d = sr.SkillDispatcher(self.registry, whitelist=wl_d, confirm_callback=_approve)
        res_d = await disp_d.dispatch("close_app", {"name": "豆包"})
        self.assertFalse(res_d.ok)
        self.assertEqual(res_d.status, "access_denied")
        self.assertEqual(res_d.data["remaining_pids"], [6100])
        self.assertIn("权限不足", res_d.message)

    async def test_no_fake_success_paths_in_other_skills(self) -> None:
        async def _approve(_req: dict[str, Any]) -> tuple[bool, str]:
            return True, "ok"

        # 1) open_app 多应用白名单未指定 name -> 必须返回 ok=False (missing_arg)，绝不假成功
        wl_multi = AppWhitelist.from_config(
            {
                "apps": {
                    "记事本": r"C:\Windows\System32\notepad.exe",
                    "豆包": r"C:\Users\Demo\AppData\Local\Doubao\Doubao.exe",
                },
                "cooldown_sec": 0.0,
            },
            popen=self.popen,
            check_exists=False,
        )
        disp = sr.SkillDispatcher(self.registry, whitelist=wl_multi, confirm_callback=_approve)
        res_open_missing = await disp.dispatch("open_app", {})
        self.assertFalse(res_open_missing.ok)
        self.assertEqual(res_open_missing.status, "missing_arg")

        res_close_missing = await disp.dispatch("close_app", {})
        self.assertFalse(res_close_missing.ok)
        self.assertEqual(res_close_missing.status, "missing_arg")

        # 2) play_motion 在无桌面动作通道（trigger_motion=None）时 -> 必须返回 ok=False (no_shell)
        res_no_shell = await disp.dispatch("play_motion", {"clip_id": "idle_stretch_01"})
        self.assertFalse(res_no_shell.ok)
        self.assertEqual(res_no_shell.status, "no_shell")

        # 3) handler 返回 None -> 必须返回 ok=False (empty_result)，不再默认成功
        with tempfile.TemporaryDirectory() as tmp:
            _write_skill(
                tmp,
                "none_skill",
                {
                    "id": "none_skill",
                    "name": "空返回技能",
                    "description": "测试 None 返回",
                    "trigger_phrases": [],
                    "tier": "read_only",
                    "entry_type": "python",
                },
                "def run(args):\n    return None\n",
            )
            reg_none = sr.SkillRegistry.from_directory(tmp)
            disp_none = sr.SkillDispatcher(reg_none)
            res_none = await disp_none.dispatch("none_skill", {})
            self.assertFalse(res_none.ok)
            self.assertEqual(res_none.status, "empty_result")


class TestSkillBridgeAndShellE2E(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.token = secrets.token_urlsafe(16)
        self.next_done: Done = Done(emotion="calm", action=None, skill=None)

        async def handler(text: str, session_id: str):
            yield Delta("好的，马上处理。")
            yield self.next_done

        self.bridge_srv = BridgeServer(
            host="127.0.0.1", port=0, generate_reply=handler, auth_token=self.token, require_auth=True
        )
        await self.bridge_srv.start()
        self.shell_srv = await shell_ws.ShellWSServer(host="127.0.0.1", port=0).start()

        self.popen = PopenRecorder()
        self.proc_ctrl = FakeProcessController()
        self.wl = AppWhitelist.from_config(
            {"apps": {"记事本": r"C:\Windows\System32\notepad.exe"}, "cooldown_sec": 0.0},
            popen=self.popen,
            check_exists=False,
            process_controller=self.proc_ctrl,
        )
        self.registry = sr.SkillRegistry.from_directory(SKILLS_DIR)
        self.dispatcher = sr.SkillDispatcher(
            self.registry,
            whitelist=self.wl,
            confirm_timeout_sec=2.0,
        )
        self.tts = FakeTTS()
        self.player = vs.AudioPlayer(FakeBackend()).start()
        self.bridge_client = vs.BridgeClient(f"ws://127.0.0.1:{self.bridge_srv.port}", self.token)
        self.svc = vs.VoiceService(
            asr=FakeASR("你好"),
            bridge=self.bridge_client,
            tts=self.tts,
            player=self.player,
            whitelist=self.wl,
            vad=make_vad(),
            skill_dispatcher=self.dispatcher,
            fast_path_enabled=False,
        )
        vs.attach_shell_ws(self.svc, self.shell_srv)

    async def asyncTearDown(self) -> None:
        await self.bridge_client.close()
        self.player.close()
        await self.shell_srv.stop()
        await self.bridge_srv.stop()

    async def test_cloud_meta_read_only_and_sensitive_confirm_flow(self) -> None:
        shell_url = f"ws://127.0.0.1:{self.shell_srv.port}"
        async with websockets.connect(shell_url) as ws:
            hello = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
            self.assertEqual(hello["type"], "hello")
            skill_ids = {s["id"] for s in hello["skills"]}
            self.assertEqual(
                skill_ids,
                {
                    "open_app",
                    "close_app",
                    "focus_app",
                    "minimize_app",
                    "media_control",
                    "tell_time",
                    "play_motion",
                    "system_info",
                    "type_text",
                },
            )

            # 1. 云端 META 触发 read_only 技能 tell_time -> 自动执行并广播 skill_result
            self.next_done = Done(
                emotion="happy",
                action=None,
                skill={"skill_id": "tell_time", "args": {}, "reason": "问时间"},
            )
            await self.svc.reply("现在几点了")
            got_result = None
            for _ in range(20):
                msg = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
                if msg.get("type") == "skill_result" and msg.get("skill_id") == "tell_time":
                    got_result = msg
                    break
            self.assertIsNotNone(got_result)
            self.assertTrue(got_result["ok"])
            self.assertIn("现在是", got_result["message"])

            # 2. 云端 META 触发 sensitive 技能 open_app -> 壳收到确认请求，错误 nonce 被忽略，正确 nonce 同意后执行
            self.next_done = Done(
                emotion="calm",
                action=None,
                skill={"skill_id": "open_app", "args": {"name": "记事本"}, "reason": "打开记事本"},
            )
            reply_task = asyncio.create_task(self.svc.reply("帮我打开记事本"))

            confirm_req = None
            for _ in range(20):
                msg = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
                if msg.get("type") == "skill_confirm_request":
                    confirm_req = msg
                    break
            self.assertIsNotNone(confirm_req)
            self.assertEqual(confirm_req["skill_id"], "open_app")
            self.assertEqual(confirm_req["tier"], "sensitive")

            # 先发错误 nonce（应被忽略，不放行）
            await ws.send(json.dumps({
                "type": "skill_confirm_reply",
                "call_id": confirm_req["call_id"],
                "nonce": "wrong-nonce",
                "approved": True,
            }))
            await asyncio.sleep(0.05)
            self.assertEqual(len(self.popen.calls), 0)

            # 再发正确 nonce 批准
            await ws.send(json.dumps({
                "type": "skill_confirm_reply",
                "call_id": confirm_req["call_id"],
                "nonce": confirm_req["nonce"],
                "approved": True,
            }))
            await asyncio.wait_for(reply_task, 3.0)
            self.assertEqual(len(self.popen.calls), 1)

            open_res = None
            for _ in range(20):
                msg = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
                if msg.get("type") == "skill_result" and msg.get("skill_id") == "open_app":
                    open_res = msg
                    break
            self.assertIsNotNone(open_res)
            self.assertTrue(open_res["ok"])

            # 3. 菜单触发 expression 技能 play_motion -> 壳收到 motion 帧 + skill_result
            await ws.send(json.dumps({
                "type": "skill_run",
                "skill_id": "play_motion",
                "args": {"clip_id": "idle_stretch_01"},
            }))
            got_motion = None
            got_motion_res = None
            for _ in range(20):
                msg = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
                if msg.get("type") == "motion":
                    got_motion = msg
                elif msg.get("type") == "skill_result" and msg.get("skill_id") == "play_motion":
                    got_motion_res = msg
                if got_motion and got_motion_res:
                    break
            self.assertEqual(got_motion, {"type": "motion", "clip_id": "idle_stretch_01"})
            self.assertTrue(got_motion_res["ok"])

            # 4. 云端触发 close_app 但应用未在运行 -> 确认后诚实返回 ok=False 并语音播报真实失败原因
            tts_before = len(self.tts.calls)
            self.next_done = Done(
                emotion="calm",
                action=None,
                skill={"skill_id": "close_app", "args": {"name": "记事本"}, "reason": "关闭记事本"},
            )
            close_task = asyncio.create_task(self.svc.reply("帮我关闭记事本"))
            close_confirm = None
            for _ in range(20):
                msg = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
                if msg.get("type") == "skill_confirm_request" and msg.get("skill_id") == "close_app":
                    close_confirm = msg
                    break
            self.assertIsNotNone(close_confirm)
            await ws.send(json.dumps({
                "type": "skill_confirm_reply",
                "call_id": close_confirm["call_id"],
                "nonce": close_confirm["nonce"],
                "approved": True,
            }))
            await asyncio.wait_for(close_task, 3.0)
            close_res = None
            for _ in range(20):
                msg = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
                if msg.get("type") == "skill_result" and msg.get("skill_id") == "close_app":
                    close_res = msg
                    break
            self.assertIsNotNone(close_res)
            self.assertFalse(close_res["ok"])
            self.assertEqual(close_res["status"], "not_running")
            # 确认失败语音也诚实播报（不再静默）
            spoken_after = self.tts.calls[tts_before:]
            self.assertTrue(any("没有在运行" in s for s in spoken_after), f"expected honest failure tts, got {spoken_after}")


class TestSkillFrontendContracts(unittest.TestCase):
    def test_menu_confirm_and_security_contracts(self) -> None:
        with open(os.path.join(WEB_DIR, "index.html"), "r", encoding="utf-8") as f:
            html = f.read()
        self.assertIn('id="skill-toast"', html)
        self.assertIn('id="skill-confirm-dialog"', html)
        self.assertIn('id="btn-skill-approve"', html)
        self.assertIn('id="btn-skill-deny"', html)

        with open(os.path.join(WEB_DIR, "ws-client.js"), "r", encoding="utf-8") as f:
            ws_js = f.read()
        for tok in ("runSkill", "sendSkillConfirmReply", "skill_confirm_request", "skill_result", 'case "motion":'):
            self.assertIn(tok, ws_js)

        with open(os.path.join(WEB_DIR, "app.js"), "r", encoding="utf-8") as f:
            app_js = f.read()
        for tok in ("renderSkillSubmenuItems", "openSkillConfirmDialog", "showSkillToast", 'label: "技能"'):
            self.assertIn(tok, app_js)

        # 确保新增代码无 shell=True 且技能目录无任意命令执行
        for path in (
            os.path.join(HERE, "skill_runtime.py"),
            os.path.join(SKILLS_DIR, "open_app", "handler.py"),
            os.path.join(SKILLS_DIR, "close_app", "handler.py"),
            os.path.join(SKILLS_DIR, "tell_time", "handler.py"),
            os.path.join(SKILLS_DIR, "play_motion", "handler.py"),
            os.path.join(SKILLS_DIR, "system_info", "handler.py"),
        ):
            with open(path, "r", encoding="utf-8") as f:
                src = f.read()
            self.assertIsNone(re.search(r"shell\s*=\s*True", src), f"shell=True found in {path}")
            self.assertNotIn("config.json", src, f"config.json referenced in {path}")


class TestCloseAppRealDeviceFixes(unittest.IsolatedAsyncioTestCase):
    def test_close_phrase_routing_handles_repeated_wake_and_colloquial_doubao(self) -> None:
        from local_router import LocalFastPathRouter, match_confirm_utterance

        wl = AppWhitelist.from_config(
            {
                "apps": {
                    "记事本": r"C:\Windows\System32\notepad.exe",
                    "豆包": {"path": r"D:\DaMoXin\Doubao\Doubao.exe"},
                },
                "cooldown_sec": 0.0,
            },
            check_exists=False,
        )
        router = LocalFastPathRouter(wl)

        # 复现真机日志中的全部失败句式
        for phrase in (
            "小鱼小鱼小鱼把豆包后台关闭。",
            "小飞鱼小飞鱼小飞鱼关闭豆包，后台，后台把豆包关了。",
            "关闭豆包后台",
            "把豆包后台进程关掉",
            "把刀包后台关了",
            "彻底杀掉豆包后台",
        ):
            m = router.route(phrase)
            self.assertIsNotNone(m, f"expected close_app route for {phrase!r}")
            self.assertEqual(m.intent, "close_app", phrase)
            self.assertEqual(m.skill_id, "close_app", phrase)
            self.assertEqual(m.args.get("name"), "豆包", phrase)

        # 否定句与闲聊仍必须拦截
        self.assertIsNone(router.route("不要关闭豆包"))
        self.assertIsNone(router.route("别把豆包后台关掉"))
        self.assertIsNone(router.route("我今天有点难过，豆包怎么老是卡"))

        # 语音确认短语解析
        self.assertTrue(match_confirm_utterance("确认"))
        self.assertTrue(match_confirm_utterance("小鱼儿，允许吧！"))
        self.assertFalse(match_confirm_utterance("取消"))
        self.assertFalse(match_confirm_utterance("别关了"))
        self.assertIsNone(match_confirm_utterance("今天天气真不错"))

    def test_subdirectory_exe_and_helper_process_tree_matching(self) -> None:
        # 复现豆包真实布局：配置为 D:\DaMoXin\Doubao\Doubao.exe，实际运行在 D:\DaMoXin\Doubao\app\Doubao.exe
        procs = [
            ProcessRecord(pid=2001, ppid=100, exe_name="Doubao.exe", exe_path=r"D:\DaMoXin\Doubao\app\Doubao.exe"),
            ProcessRecord(pid=2002, ppid=2001, exe_name="Doubao.exe", exe_path=r"D:\DaMoXin\Doubao\app\Doubao.exe"),
            ProcessRecord(pid=2003, ppid=100, exe_name="DoubaoHelper.exe", exe_path=r"D:\DaMoXin\Doubao\app\DoubaoHelper.exe"),
            ProcessRecord(pid=9999, ppid=100, exe_name="notepad.exe", exe_path=r"C:\Windows\System32\notepad.exe"),
        ]
        ctrl = FakeProcessController(procs, graceful_windows=0, graceful_exits=False)
        wl = AppWhitelist.from_config(
            {"apps": {"豆包": {"path": r"D:\DaMoXin\Doubao\Doubao.exe"}}, "cooldown_sec": 0.0},
            check_exists=False,
            process_controller=ctrl,
            sleep=lambda _s: None,
        )
        res = wl.close_app("豆包", graceful_timeout_sec=0.5, terminate_wait_sec=0.2)
        self.assertTrue(res.ok)
        self.assertEqual(res.reason, "terminated")
        self.assertEqual(set(res.closed_pids), {2001, 2002, 2003})
        self.assertEqual(res.remaining_pids, ())
        # 绝不误杀无关进程
        self.assertEqual([p.pid for p in ctrl.procs], [9999])

    def test_resolve_skills_dir_falls_back_to_config_sibling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            sib_skills = os.path.join(tmp, "skills")
            os.makedirs(sib_skills, exist_ok=True)
            # 模拟打包态 default_skills_dir 不存在
            orig = sr.default_skills_dir
            try:
                sr.default_skills_dir = lambda: os.path.join(tmp, "nonexistent_backend_skills")
                resolved = sr.resolve_skills_dir("", config_path=cfg_path)
            finally:
                sr.default_skills_dir = orig
            self.assertEqual(os.path.normcase(resolved), os.path.normcase(sib_skills))

    def test_load_skills_with_fallback_chain_and_logging(self) -> None:
        """验证打包态下相对路径/缺失目录回退链、自动补种与已加载技能名日志。"""
        import shutil
        with tempfile.TemporaryDirectory() as tmp:
            # 模拟打包态目录结构: resources/backend/skills, resources/defaults/skills, appdata/config.json
            resources_dir = os.path.join(tmp, "resources")
            backend_skills = os.path.join(resources_dir, "backend", "skills")
            defaults_skills = os.path.join(resources_dir, "defaults", "skills")
            appdata_dir = os.path.join(tmp, "appdata")
            os.makedirs(appdata_dir, exist_ok=True)
            cfg_path = os.path.join(appdata_dir, "config.json")
            with open(cfg_path, "w", encoding="utf-8") as f:
                f.write("{}")

            # 仅在 defaults/skills 中放入 tell_time 与 close_app（模拟 backend/skills 尚未存在或缺失）
            shutil.copytree(os.path.join(SKILLS_DIR, "tell_time"), os.path.join(defaults_skills, "tell_time"))
            shutil.copytree(os.path.join(SKILLS_DIR, "close_app"), os.path.join(defaults_skills, "close_app"))

            orig_default = sr.default_skills_dir
            orig_pkg = sr.packaged_defaults_skills_dir
            try:
                sr.default_skills_dir = lambda: backend_skills
                sr.packaged_defaults_skills_dir = lambda: defaults_skills

                # 1. 旧配置里写相对路径 "skills"：应解析到 appdata/skills 并从 defaults/skills 补种加载
                with self.assertLogs("skills", level="INFO") as cm:
                    reg, loaded_dir = sr.load_skills_with_fallback("skills", config_path=cfg_path)
                self.assertEqual(os.path.normcase(loaded_dir), os.path.normcase(os.path.join(appdata_dir, "skills")))
                self.assertIsNotNone(reg.get("tell_time"))
                self.assertIsNotNone(reg.get("close_app"))
                joined_logs = "\n".join(cm.output)
                self.assertIn("close_app", joined_logs)
                self.assertIn("tell_time", joined_logs)

                # 2. 显式配置了不存在的目录且无法补种时，应回退到 defaults/skills 并成功加载
                nonexistent = os.path.join(tmp, "does_not_exist_dir")
                orig_seed = sr.seed_builtin_skills
                try:
                    def _fail_seed(_target, **_kw):
                        raise PermissionError("read-only target")

                    sr.seed_builtin_skills = _fail_seed
                    with self.assertLogs("skills", level="INFO") as cm2:
                        reg2, loaded_dir2 = sr.load_skills_with_fallback(nonexistent, config_path=cfg_path)
                finally:
                    sr.seed_builtin_skills = orig_seed
                self.assertGreaterEqual(reg2.count, 2)
                self.assertIsNotNone(reg2.get("close_app"))
                self.assertTrue(os.path.isdir(loaded_dir2))
                self.assertIn("skills fallback succeeded", "\n".join(cm2.output))
            finally:
                sr.default_skills_dir = orig_default
                sr.packaged_defaults_skills_dir = orig_pkg

    async def test_local_router_hit_logs_locally_and_never_falls_through(self) -> None:
        """验证本地快路径命中时记录 local_router hit 日志，且不穿透到云端。"""
        wl = AppWhitelist.from_config(
            {"apps": {"豆包": {"path": r"D:\DaMoXin\Doubao\Doubao.exe"}}, "cooldown_sec": 0.0},
            check_exists=False,
        )
        reg = sr.SkillRegistry.from_directory(SKILLS_DIR)
        disp = sr.SkillDispatcher(
            reg,
            whitelist=wl,
            confirm_callback=lambda _req: asyncio.sleep(0, result=(False, "denied_by_user")),
        )
        player = vs.AudioPlayer(FakeBackend()).start()

        class NeverCalledBridge:
            def __init__(self) -> None:
                self.called = False

            async def chat(self, _text: str):
                self.called = True
                yield {"type": "done", "emotion": "calm", "action": None}

        bridge = NeverCalledBridge()
        svc = vs.VoiceService(
            asr=FakeASR("关闭豆包"),
            bridge=bridge,  # type: ignore[arg-type]
            mode="local",
            tts=FakeTTS(),
            player=player,
            whitelist=wl,
            vad=make_vad(),
            skill_dispatcher=disp,
            fast_path_enabled=True,
            fast_path_cue_mode="silent",
        )
        try:
            with self.assertLogs("voice", level="INFO") as cm:
                res = await svc.reply("帮我关闭豆包")
            self.assertIsNotNone(res)
            self.assertTrue(res.get("local_handled"))
            self.assertEqual(res.get("skill_id"), "close_app")
            self.assertFalse(bridge.called, "local_router hit must not fall through to cloud")
            logs_text = "\n".join(cm.output)
            self.assertIn("local_router hit:", logs_text)
            self.assertIn("close_app", logs_text)
        finally:
            player.stop()

    async def test_voice_confirm_completes_close_app_end_to_end(self) -> None:
        procs = [
            ProcessRecord(pid=3101, ppid=1, exe_name="Doubao.exe", exe_path=r"D:\DaMoXin\Doubao\app\Doubao.exe"),
        ]
        ctrl = FakeProcessController(procs, graceful_windows=0, graceful_exits=False)
        wl = AppWhitelist.from_config(
            {"apps": {"豆包": {"path": r"D:\DaMoXin\Doubao\Doubao.exe"}}, "cooldown_sec": 0.0},
            check_exists=False,
            process_controller=ctrl,
            sleep=lambda _s: None,
        )
        reg = sr.SkillRegistry.from_directory(SKILLS_DIR)
        disp = sr.SkillDispatcher(reg, whitelist=wl, confirm_timeout_sec=5.0)
        ws_server = shell_ws.ShellWSServer(host="127.0.0.1", port=0)
        await ws_server.start()
        player = vs.AudioPlayer(FakeBackend()).start()
        svc = vs.VoiceService(
            asr=FakeASR("确认"),
            bridge=vs.BridgeClient("ws://127.0.0.1:1", "tok"),
            tts=FakeTTS(),
            player=player,
            whitelist=wl,
            vad=make_vad(),
            skill_dispatcher=disp,
            fast_path_cue_mode="beep",
        )
        vs.attach_shell_ws(svc, ws_server)

        try:
            async with websockets.connect(f"ws://127.0.0.1:{ws_server.port}") as ws:
                _hello = json.loads(await asyncio.wait_for(ws.recv(), 2.0))

                # 1. 用户说“把豆包后台关闭” -> 弹出确认请求
                reply_task = asyncio.create_task(svc.reply("小鱼小鱼小鱼把豆包后台关闭。"))
                confirm_req = None
                for _ in range(10):
                    msg = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
                    if msg.get("type") == "skill_confirm_request":
                        confirm_req = msg
                        break
                self.assertIsNotNone(confirm_req)
                self.assertTrue(ws_server.has_pending_confirm())

                # 2. 用户无需鼠标点击，直接语音说“确认” -> 不触发 barge-in 取消，直接批准并关闭弹窗
                from test_voice import silence, tone
                pcm = silence(200) + tone(500) + silence(700)
                await svc.feed_audio(pcm)

                done = await asyncio.wait_for(reply_task, 3.0)
                self.assertIsNotNone(done)
                self.assertTrue(done["local_handled"])
                self.assertTrue(done["ok"])
                self.assertEqual(done["status"], "ok")
                self.assertEqual(ctrl.procs, [])

                # 前端应收到 skill_confirm_closed 通知自动关闭弹窗
                closed_seen = False
                for _ in range(15):
                    try:
                        msg = json.loads(await asyncio.wait_for(ws.recv(), 0.5))
                    except asyncio.TimeoutError:
                        break
                    if msg.get("type") == "skill_confirm_closed" and msg.get("approved") is True:
                        closed_seen = True
                        break
                self.assertTrue(closed_seen, "shell client should receive skill_confirm_closed")
        finally:
            player.close()
            await ws_server.stop()

    async def test_configurable_local_whitelist_auto_approve_does_not_bypass_cloud(self) -> None:
        procs = [
            ProcessRecord(pid=4101, ppid=1, exe_name="Doubao.exe", exe_path=r"D:\DaMoXin\Doubao\app\Doubao.exe"),
        ]
        ctrl = FakeProcessController(procs, graceful_windows=0, graceful_exits=False)
        popen = PopenRecorder()
        wl = AppWhitelist.from_config(
            {"apps": {"豆包": {"path": r"D:\DaMoXin\Doubao\Doubao.exe"}}, "cooldown_sec": 0.0},
            popen=popen,
            check_exists=False,
            process_controller=ctrl,
            sleep=lambda _s: None,
        )
        reg = sr.SkillRegistry.from_directory(SKILLS_DIR)
        disp = sr.SkillDispatcher(
            reg,
            whitelist=wl,
            confirm_callback=None,  # 无弹窗通道
            auto_approve_open_apps=["豆包"],
            auto_approve_close_local=True,  # 即使传入 True 也必须强制忽略，close_app 始终需确认
        )
        self.assertFalse(disp.auto_approve_close_local)

        # 1. 云端来源 open_app 即使在 auto_approve_open_apps 里也绝不免确认！
        cloud_open = await disp.dispatch("open_app", {"name": "豆包"}, source="cloud")
        self.assertFalse(cloud_open.ok)
        self.assertEqual(cloud_open.status, "denied_no_shell")
        self.assertEqual(len(popen.calls), 0)

        # 2. close_app 无论本地快路径、菜单还是云端都始终需要确认！
        for src in ("local_fastpath", "menu", "cloud"):
            close_res = await disp.dispatch("close_app", {"name": "豆包"}, source=src)
            self.assertFalse(close_res.ok, f"close_app must always confirm for source={src}")
            self.assertEqual(close_res.status, "denied_no_shell")
        self.assertEqual(len(ctrl.procs), 1)

        # 3. 用户语音（local_fastpath）与菜单（menu）发起的 open_app 命中 auto_approve_open_apps 自动放行
        local_open = await disp.dispatch("open_app", {"name": "豆包"}, source="local_fastpath")
        self.assertTrue(local_open.ok)
        self.assertEqual(local_open.status, "ok")
        self.assertEqual(len(popen.calls), 1)

        # 重置冷却后测试 menu 来源自动放行
        disp._last_run.clear()
        menu_open = await disp.dispatch("open_app", {"name": "豆包"}, source="menu")
        self.assertTrue(menu_open.ok)
        self.assertEqual(len(popen.calls), 2)

    async def test_open_app_per_app_remember_allow_flow_and_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "config.json")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({"skills": {"auto_approve_open_apps": []}}, f, ensure_ascii=False)

            popen = PopenRecorder()
            wl = AppWhitelist.from_config(
                {
                    "apps": {
                        "记事本": r"C:\Windows\System32\notepad.exe",
                        "计算器": r"C:\Windows\System32\calc.exe",
                    },
                    "cooldown_sec": 0.0,
                },
                popen=popen,
                check_exists=False,
            )
            reg = sr.SkillRegistry.from_directory(SKILLS_DIR)
            confirm_reqs: list[dict[str, Any]] = []

            async def confirm_cb(req: dict[str, Any]) -> tuple[bool, str, bool]:
                confirm_reqs.append(req)
                # 首次打开记事本时用户勾选“以后直接打开”
                remember = req.get("skill_id") == "open_app" and req.get("target_app") == "记事本"
                return (True, "ok", remember)

            disp = sr.SkillDispatcher(reg, whitelist=wl, confirm_callback=confirm_cb)
            player = vs.AudioPlayer(FakeBackend()).start()
            svc = vs.VoiceService(
                asr=FakeASR("打开记事本"),
                bridge=None,
                mode="local",
                tts=FakeTTS(),
                player=player,
                whitelist=wl,
                vad=make_vad(),
                skill_dispatcher=disp,
                config_path=cfg_path,
            )
            try:
                # 1. 首次本地打开记事本 -> 弹窗确认，can_remember=True，用户选择“以后直接打开”
                r1 = await disp.dispatch("open_app", {"name": "记事本"}, source="local_fastpath")
                self.assertTrue(r1.ok)
                self.assertEqual(len(confirm_reqs), 1)
                self.assertTrue(confirm_reqs[0]["can_remember"])
                self.assertEqual(confirm_reqs[0]["target_app"], "记事本")

                # 持久化检查：config.json 已记录“记事本”
                with open(cfg_path, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                self.assertIn("记事本", saved["skills"]["auto_approve_open_apps"])

                # 2. 第二次语音 & 菜单打开记事本 -> 自动放行，不再弹窗
                disp._last_run.clear()
                r2 = await disp.dispatch("open_app", {"name": "记事本"}, source="local_fastpath")
                self.assertTrue(r2.ok)
                disp._last_run.clear()
                r3 = await disp.dispatch("open_app", {"name": "记事本"}, source="menu")
                self.assertTrue(r3.ok)
                self.assertEqual(len(confirm_reqs), 1, "remembered app should auto-open for voice & menu")

                # 3. 云端发起打开记事本 -> 仍然必须确认且不允许记住
                disp._last_run.clear()
                r_cloud = await disp.dispatch("open_app", {"name": "记事本"}, source="cloud")
                self.assertTrue(r_cloud.ok)
                self.assertEqual(len(confirm_reqs), 2)
                self.assertFalse(confirm_reqs[1]["can_remember"])

                # 4. 打开另一个未记住的应用（计算器）-> 仍需首次确认
                disp._last_run.clear()
                r_calc = await disp.dispatch("open_app", {"name": "计算器"}, source="local_fastpath")
                self.assertTrue(r_calc.ok)
                self.assertEqual(len(confirm_reqs), 3)
                self.assertTrue(confirm_reqs[2]["can_remember"])

                # 5. close_app 即使对记事本也始终确认且 can_remember=False
                disp._last_run.clear()
                await disp.dispatch("close_app", {"name": "记事本"}, source="local_fastpath")
                self.assertEqual(len(confirm_reqs), 4)
                self.assertFalse(confirm_reqs[3]["can_remember"])
            finally:
                player.close()

    def test_real_harmless_dummy_process_close_and_no_fake_success(self) -> None:
        """使用真实无害虚拟进程（Windows ping.exe，绝不触碰豆包）验证端到端关闭与零假成功。"""
        import subprocess
        import sys

        if sys.platform != "win32":
            self.skipTest("Windows-only real process test")

        dummy_exe = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "PING.EXE")
        if not os.path.isfile(dummy_exe):
            self.skipTest("PING.EXE not available")

        # 启动无害本地环回 ping 进程（静默休眠 ~30s）
        proc = subprocess.Popen(
            [dummy_exe, "127.0.0.1", "-n", "30"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
        )
        try:
            self.assertIsNone(proc.poll(), "dummy process should be alive before close_app")
            wl = AppWhitelist.from_config(
                {"apps": {"测试虚拟进程": {"path": dummy_exe}}, "cooldown_sec": 0.0},
                check_exists=True,
            )
            res = wl.close_app("测试虚拟进程", graceful_timeout_sec=0.3, terminate_wait_sec=2.0)
            self.assertTrue(res.ok, f"expected dummy process closed, got {res}")
            self.assertIn(proc.pid, res.closed_pids)
            self.assertEqual(res.remaining_pids, ())
            # 操作系统级复核：进程确实已退出
            proc.wait(timeout=2.0)
            self.assertIsNotNone(proc.poll())

            # 再次关闭必须诚实返回 not_running，绝不假成功
            res2 = wl.close_app("测试虚拟进程", graceful_timeout_sec=0.2, terminate_wait_sec=0.5)
            self.assertFalse(res2.ok)
            self.assertEqual(res2.reason, "not_running")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)

        # 确认权限拒绝/残留进程时绝不假成功
        stuck_ctrl = FakeProcessController(
            [ProcessRecord(pid=8801, ppid=1, exe_name="Doubao.exe", exe_path=r"D:\DaMoXin\Doubao\app\Doubao.exe")],
            graceful_windows=0,
            deny_pids={8801},
        )
        wl_stuck = AppWhitelist.from_config(
            {"apps": {"豆包": {"path": r"D:\DaMoXin\Doubao\Doubao.exe"}}, "cooldown_sec": 0.0},
            check_exists=False,
            process_controller=stuck_ctrl,
            sleep=lambda _s: None,
        )
        stuck_res = wl_stuck.close_app("豆包", graceful_timeout_sec=0.2, terminate_wait_sec=0.2)
        self.assertFalse(stuck_res.ok)
        self.assertEqual(stuck_res.reason, "access_denied")
        self.assertEqual(stuck_res.remaining_pids, (8801,))


if __name__ == "__main__":
    unittest.main(verbosity=2)
