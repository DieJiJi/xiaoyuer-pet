# test_six_issues.py
"""
6 项核心需求专项自动化测试（含真机日志话术回归）：
1. DeepSeek 直连配置、流式对话、人设提示词与密钥安全（绝不记日志）；
2. 桌宠缩放滑块与设置窗口解耦、平滑中间值、实时预览与持久化；
3. 文件夹批量扫描 (.exe/.lnk) + 文件选择器、去重/危险过滤、白名单热重载；
4. “记住允许打开”持久化与二次免确认校验，以及 close_app 始终确认红线；
5. type_text 语音打字技能（剪贴板粘贴/SendInput Unicode、确认层、诚实结果、真机话术）；
6. 云端混合模式：本地动作后强制云端语音确认，云端失败/空回复降级朗读本地提示句。
"""
from __future__ import annotations

import asyncio
import http.server
import json
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from typing import Any

import voice_service as vs
from bridge_server import BridgeServer, Delta, Done
from local_router import LocalFastPathRouter
from skill_runtime import SkillDispatcher, SkillRegistry, default_skills_dir
from test_voice import FakeASR, FakeBackend, FakeTTS, PopenRecorder, make_vad
from whitelist import AppWhitelist, ProcessRecord

HERE = os.path.dirname(os.path.abspath(__file__))
SHELL_DIR = os.path.join(HERE, "shell")


class _FakeProcessController:
    def __init__(self, procs: list[ProcessRecord]) -> None:
        self._procs = list(procs)
        self.focused: list[set[int]] = []
        self.terminated: list[int] = []

    def list_processes(self) -> list[ProcessRecord]:
        return list(self._procs)

    def request_graceful_close(self, pids: set[int]) -> int:
        return 0

    def terminate_pid(self, pid: int) -> bool:
        self.terminated.append(pid)
        self._procs = [p for p in self._procs if p.pid != pid]
        return True

    def focus_pids(self, pids: set[int]) -> int:
        self.focused.append(set(pids))
        return 1 if pids else 0

    def minimize_pids(self, pids: set[int]) -> int:
        return 1 if pids else 0


class _LogCaptureHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(self.format(record))


class TestIssue1DeepSeekDirect(unittest.IsolatedAsyncioTestCase):
    async def test_deepseek_streaming_persona_and_no_key_leak_in_logs(self) -> None:
        received_requests: list[dict[str, Any]] = []
        secret_key = "sk-deepseek-super-secret-999999"

        class SSEHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                received_requests.append({
                    "path": self.path,
                    "auth": self.headers.get("Authorization"),
                    "body": body,
                })
                if body.get("messages", [{}])[-1].get("content") == "TRIGGER_ERROR":
                    self.send_response(401)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(f'{{"error":"invalid key {secret_key}"}}'.encode("utf-8"))
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                chunks = [
                    {"choices": [{"delta": {"content": "你好呀，"}}]},
                    {"choices": [{"delta": {"content": "我是小鱼儿！"}}]},
                ]
                for ch in chunks:
                    line = f"data: {json.dumps(ch, ensure_ascii=False)}\n\n".encode("utf-8")
                    self.wfile.write(line)
                    self.wfile.flush()
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

            def log_message(self, fmt: str, *args: Any) -> None:
                return

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), SSEHandler)
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()

        cap = _LogCaptureHandler()
        voice_logger = logging.getLogger("voice")
        voice_logger.addHandler(cap)
        try:
            client = vs.DeepSeekClient(
                base_url=f"http://127.0.0.1:{port}/v1",
                api_key=secret_key,
                model="deepseek-chat",
                persona_prompt="你是可爱的小鱼儿桌宠。",
                timeout=10.0,
            )
            self.assertNotIn(secret_key, repr(client))

            events = []
            async for ev in client.chat("打个招呼吧"):
                events.append(ev)

            deltas = [e["text"] for e in events if e["type"] == "delta"]
            dones = [e for e in events if e["type"] == "done"]
            self.assertEqual("".join(deltas), "你好呀，我是小鱼儿！")
            self.assertEqual(len(dones), 1)
            self.assertEqual(received_requests[0]["path"], "/v1/chat/completions")
            self.assertEqual(received_requests[0]["auth"], f"Bearer {secret_key}")
            self.assertEqual(received_requests[0]["body"]["model"], "deepseek-chat")
            self.assertTrue(received_requests[0]["body"]["stream"])
            self.assertEqual(received_requests[0]["body"]["messages"][0]["role"], "system")
            self.assertIn("可爱的小鱼儿桌宠", received_requests[0]["body"]["messages"][0]["content"])

            # 错误消息中密钥必须被脱敏，绝不泄露
            with self.assertRaises(vs.BridgeAuthError) as ctx:
                async for _ in client.chat("TRIGGER_ERROR"):
                    pass
            self.assertNotIn(secret_key, str(ctx.exception))

            # 任何日志行都不包含密钥
            joined_logs = "\n".join(cap.records)
            self.assertNotIn(secret_key, joined_logs)
        finally:
            voice_logger.removeHandler(cap)
            srv.shutdown()
            srv.server_close()

    def test_deepseek_user_data_config_roundtrip(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node runtime not available")

        with tempfile.TemporaryDirectory() as tmpdir:
            js = r"""
const assert = require("assert");
const path = require("path");
const ud = require(path.join(process.env.PET_SHELL_DIR, "user-data.js"));

const cfgPath = path.join(process.env.PET_TEST_TMP, "config.json");
ud.applyWizardSettings(cfgPath, {
  mode: "deepseek",
  deepseekBaseUrl: "https://api.deepseek.com/v1",
  deepseekApiKey: "sk-ds-user-only-key",
  deepseekModel: "deepseek-reasoner",
  deepseekPersonaPrompt: "你是元气满满的小鱼儿。",
  asrProvider: "mock",
});
const cfg = ud.readUserConfig(cfgPath);
assert.strictEqual(ud.resolveServiceMode(cfg), "deepseek");
assert.strictEqual(cfg.mode, "deepseek");
assert.strictEqual(cfg.bridge.enabled, false);
assert.strictEqual(cfg.deepseek.base_url, "https://api.deepseek.com/v1");
assert.strictEqual(cfg.deepseek.api_key, "sk-ds-user-only-key");
assert.strictEqual(cfg.deepseek.model, "deepseek-reasoner");
assert.strictEqual(cfg.deepseek.persona_prompt, "你是元气满满的小鱼儿。");
assert.strictEqual(ud.needsFirstRunSetup(cfg, {}), false);

const extracted = ud.extractWizardSettings(cfg, { scale: 1.35, autoStart: false });
assert.strictEqual(extracted.mode, "deepseek");
assert.strictEqual(extracted.deepseekModel, "deepseek-reasoner");
assert.strictEqual(extracted.deepseekPersonaPrompt, "你是元气满满的小鱼儿。");
assert.strictEqual(extracted.scale, 1.35);

// 占位 key 在 deepseek 模式下应触发首次引导
ud.writeUserConfig(cfgPath, { deepseek: { api_key: "<DEEPSEEK_API_KEY>" } });
assert.strictEqual(ud.needsFirstRunSetup(ud.readUserConfig(cfgPath), {}), true);
"""
            env = dict(os.environ, PET_SHELL_DIR=SHELL_DIR, PET_TEST_TMP=tmpdir)
            res = subprocess.run([node, "-e", js], env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(res.returncode, 0, f"node failed:\n{res.stderr}\n{res.stdout}")


class TestIssue2ResizeSliderDecoupled(unittest.TestCase):
    def test_setup_slider_decoupled_and_smooth_middle_values(self) -> None:
        with open(os.path.join(SHELL_DIR, "setup.html"), "r", encoding="utf-8") as f:
            setup_html = f.read()
        with open(os.path.join(SHELL_DIR, "setup-preload.js"), "r", encoding="utf-8") as f:
            setup_preload = f.read()
        with open(os.path.join(SHELL_DIR, "main.js"), "r", encoding="utf-8") as f:
            main_js = f.read()
        with open(os.path.join(SHELL_DIR, "web", "app.js"), "r", encoding="utf-8") as f:
            app_js = f.read()

        # 1. 设置窗口具备独立平滑滑块（step="0.01"），支持 live preview (persist: false) 与持久化 (persist: true)
        self.assertIn('id="pet-scale-slider"', setup_html)
        self.assertIn('step="0.01"', setup_html)
        self.assertIn("api.setPetScale(target, { persist: false })", setup_html)
        self.assertIn("api.setPetScale(s, { persist: true })", setup_html)
        self.assertIn("setup:set-scale", setup_preload)
        self.assertIn('ipcMain.handle("setup:set-scale"', main_js)

        # 2. main.js 的 setWindowScale 仅缩放 mainWindow，绝不改动 setupWindow 尺寸
        start = main_js.index("function setWindowScale(")
        end = main_js.index("function stopWindowDrag(")
        scale_fn = main_js[start:end]
        self.assertIn("mainWindow.setBounds", scale_fn)
        self.assertNotIn("setupWindow.setBounds", scale_fn)

        # 3. 右键菜单滑块拖动时不因 host.onStateChange 回推被覆盖跳动
        self.assertIn("typeof st.scale === \"number\" && !isSliderResizing", app_js)


class TestIssue3FolderBrowseAndHotReload(unittest.IsolatedAsyncioTestCase):
    def test_folder_browse_and_file_picker_dedupe_and_filter_dangerous(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node runtime not available")

        with tempfile.TemporaryDirectory() as tmpdir:
            js = r"""
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const scanner = require(path.join(process.env.PET_SHELL_DIR, "shortcut-scanner.js"));

(async () => {
  const root = process.env.PET_TEST_TMP;
  const sub = path.join(root, "apps");
  fs.mkdirSync(sub, { recursive: true });

  const safeExe1 = path.join(sub, "MyApp.exe");
  const safeExe2 = path.join(sub, "ZCode.exe");
  const cmdExe = path.join(sub, "cmd.exe");
  const psExe = path.join(sub, "powershell.exe");
  const uninstExe = path.join(sub, "unins000.exe");
  const lnkDup = path.join(root, "MyApp - 快捷方式.lnk");
  const lnkDanger = path.join(root, "Terminal.lnk");

  for (const f of [safeExe1, safeExe2, cmdExe, psExe, uninstExe, lnkDup, lnkDanger]) {
    fs.writeFileSync(f, "stub");
  }

  const fakeReadLink = (lnkPath) => {
    if (lnkPath === lnkDup) return { target: safeExe1, args: "", cwd: sub };
    if (lnkPath === lnkDanger) return { target: cmdExe, args: "", cwd: sub };
    throw new Error("bad lnk");
  };

  // 1. 文件夹批量扫描：应包含 .exe 和 .lnk，自动去重，并拦截 cmd.exe/powershell.exe/unins000.exe
  const folderRes = await scanner.scanFolderForApps(root, {
    readShortcutLink: fakeReadLink,
    checkExists: true,
  });
  assert.strictEqual(folderRes.ok, true);
  const paths = folderRes.items.map((x) => x.path.toLowerCase()).sort();
  assert.deepStrictEqual(paths, [safeExe1.toLowerCase(), safeExe2.toLowerCase()].sort());
  assert.ok(folderRes.skippedDangerousCount >= 2, "expected dangerous exes to be counted");

  // 2. 文件选择器：去重并拦截危险程序
  const pickRes = await scanner.resolvePickedAppFiles(
    [safeExe1, lnkDup, cmdExe, psExe, safeExe2],
    { readShortcutLink: fakeReadLink, checkExists: true }
  );
  assert.strictEqual(pickRes.ok, true);
  assert.strictEqual(pickRes.items.length, 2);
  assert.ok(pickRes.rejected.some((r) => r.reason === "dangerous_exe"));
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
            env = dict(os.environ, PET_SHELL_DIR=SHELL_DIR, PET_TEST_TMP=tmpdir)
            res = subprocess.run([node, "-e", js], env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(res.returncode, 0, f"node failed:\n{res.stderr}\n{res.stdout}")

    async def test_whitelist_hot_reload_without_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            app_exe = os.path.join(tmpdir, "ZCode.exe")
            with open(app_exe, "wb") as f:
                f.write(b"MZ")
            cfg_path = os.path.join(tmpdir, "config.json")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({"mode": "local", "whitelist": {"apps": {}}}, f)

            wl = AppWhitelist.from_config({"apps": {}}, popen=PopenRecorder(), check_exists=True)
            reg = SkillRegistry.from_directory(default_skills_dir())
            disp = SkillDispatcher(reg, whitelist=wl, auto_approve_open_local=True)
            player = vs.AudioPlayer(FakeBackend()).start()
            svc = vs.VoiceService(
                asr=FakeASR([]),
                bridge=None,
                tts=FakeTTS(),
                player=player,
                whitelist=wl,
                vad=make_vad(),
                mode="local",
                skill_dispatcher=disp,
                config_path=cfg_path,
            )
            try:
                # 热重载前不在白名单
                self.assertIsNone(svc.local_router.route("打开Z code"))

                # 模拟设置页原子写入新白名单
                with open(cfg_path, "w", encoding="utf-8") as f:
                    json.dump(
                        {"mode": "local", "whitelist": {"apps": {"ZCode.exe": app_exe}}},
                        f,
                        ensure_ascii=False,
                    )

                # 无需重启，reply() 自动检测变动并热重载白名单
                res = await svc.reply("打开Z code。")
                self.assertIsNotNone(res)
                self.assertTrue(res["local_handled"])
                self.assertEqual(res["skill_id"], "open_app")
                self.assertEqual(res["target"], "ZCode.exe")
                self.assertTrue(res["ok"])
            finally:
                player.close()


class TestIssue4RememberAllowOpenFix(unittest.IsolatedAsyncioTestCase):
    async def test_remember_open_persists_and_second_open_skips_confirm_while_close_always_confirms(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            zcode_exe = os.path.join(tmpdir, "ZCode.exe")
            with open(zcode_exe, "wb") as f:
                f.write(b"MZ")
            cfg_path = os.path.join(tmpdir, "config.json")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "mode": "local",
                        "whitelist": {"cooldown_sec": 0.0, "apps": {"ZCode.exe": zcode_exe}},
                        "skills": {"enabled": True, "auto_approve_open_apps": []},
                    },
                    f,
                    ensure_ascii=False,
                )

            popen_rec = PopenRecorder()
            proc_ctrl = _FakeProcessController([
                ProcessRecord(pid=5555, ppid=1, exe_name="ZCode.exe", exe_path=zcode_exe),
            ])
            wl = AppWhitelist.from_config(
                {"cooldown_sec": 0.0, "apps": {"ZCode.exe": zcode_exe}},
                popen=popen_rec,
                check_exists=True,
                process_controller=proc_ctrl,
            )
            reg = SkillRegistry.from_directory(default_skills_dir())

            confirm_requests: list[dict[str, Any]] = []

            async def confirm_cb(req: dict[str, Any]) -> tuple[bool, str, bool]:
                confirm_requests.append(dict(req))
                # 第一次打开时勾选“以后直接打开”
                if req["skill_id"] == "open_app":
                    return True, "ok", True
                # close_app 拒绝或允许均需弹窗，这里返回允许以验证弹窗被触发
                return True, "ok", False

            fake_now = [100.0]
            disp = SkillDispatcher(
                reg,
                whitelist=wl,
                confirm_callback=confirm_cb,
                auto_approve_close_local=True,  # 即便错误传入 True，也必须被强制为 False
                clock=lambda: fake_now[0],
            )
            player = vs.AudioPlayer(FakeBackend()).start()
            svc = vs.VoiceService(
                asr=FakeASR([]),
                bridge=None,
                tts=FakeTTS(),
                player=player,
                whitelist=wl,
                vad=make_vad(),
                mode="local",
                skill_dispatcher=disp,
                config_path=cfg_path,
            )
            try:
                # 第 1 次打开：触发确认，并记住允许
                r1 = await svc.reply("打开Z code。")
                self.assertTrue(r1["ok"])
                self.assertEqual(len(confirm_requests), 1)
                self.assertTrue(confirm_requests[0]["can_remember"])

                # 校验持久化写入到 config.json
                with open(cfg_path, "r", encoding="utf-8") as f:
                    saved_cfg = json.load(f)
                self.assertIn("ZCode.exe", saved_cfg["skills"]["auto_approve_open_apps"])

                # 推进虚拟时钟超过 1.5s 技能冷却
                fake_now[0] += 5.0

                # 第 2 次打开：绝不再弹确认弹窗
                r2 = await svc.reply("打开 ZCode.exe")
                self.assertTrue(r2["ok"])
                self.assertEqual(len(confirm_requests), 1, "second open_app must NOT ask for confirmation")

                # 验证 close_app 永远需要确认（即使 ZCode.exe 已被记住允许打开）
                r_close = await svc.reply("关闭z code的后台。")
                self.assertTrue(r_close["ok"])
                self.assertEqual(len(confirm_requests), 2, "close_app must ALWAYS require confirmation")
                self.assertEqual(confirm_requests[1]["skill_id"], "close_app")
                self.assertFalse(confirm_requests[1]["can_remember"])

                # 模拟进程重启后重新读取 config.json，验证持久化依然免确认
                reloaded_cfg = vs.load_config(cfg_path)
                disp2 = SkillDispatcher(
                    reg,
                    whitelist=wl,
                    confirm_callback=confirm_cb,
                    auto_approve_open_apps=reloaded_cfg["skills"]["auto_approve_open_apps"],
                )
                r3 = await disp2.dispatch("open_app", {"name": "zcode.exe"}, source="local_fastpath")
                self.assertTrue(r3.ok)
                self.assertEqual(len(confirm_requests), 2, "restarted dispatcher must remember persisted open_app")
            finally:
                player.close()


class TestIssue5TypeTextSkillAndRealDeviceUtterances(unittest.IsolatedAsyncioTestCase):
    def _make_whitelist(self) -> AppWhitelist:
        return AppWhitelist.from_config(
            {
                "apps": {
                    "豆包": "D:\\Apps\\Doubao\\Doubao.exe",
                    "UU加速器": "D:\\Apps\\UU\\uu.exe",
                    "UU远程": "D:\\Apps\\UURemote\\UURemote.exe",
                    "ZCode.exe": "D:\\Apps\\ZCode\\ZCode.exe",
                },
                "aliases": {},
            },
            check_exists=False,
        )

    def test_real_device_log_utterances_routing(self) -> None:
        wl = self._make_whitelist()
        router = LocalFastPathRouter(wl)

        # 真机日志中的 type_text 话术与核心输入话术
        m1 = router.route("在此见面输入我喜欢你。")
        self.assertIsNotNone(m1)
        self.assertEqual(m1.skill_id, "type_text")
        self.assertEqual(m1.args["text"], "我喜欢你")

        m2 = router.route("在z code里面输入我喜欢你。")
        self.assertIsNotNone(m2)
        self.assertEqual(m2.skill_id, "type_text")
        self.assertEqual(m2.args["text"], "我喜欢你")
        self.assertEqual(m2.args.get("app"), "ZCode.exe")

        m3 = router.route("输入我喜欢你")
        self.assertIsNotNone(m3)
        self.assertEqual(m3.skill_id, "type_text")
        self.assertEqual(m3.args["text"], "我喜欢你")

        m4 = router.route("帮我打字今天天气真好")
        self.assertIsNotNone(m4)
        self.assertEqual(m4.skill_id, "type_text")
        self.assertEqual(m4.args["text"], "今天天气真好")

        # 否定句与疑问句绝不误触发 type_text
        self.assertIsNone(router.route("别输入我喜欢你"))
        self.assertIsNone(router.route("怎么输入我喜欢你？"))

        # 真机日志中的其他真实话术回归
        for utterance, expected_skill, expected_app in (
            ("关闭豆宝后台。", "close_app", "豆包"),
            ("打开刀博。", "open_app", "豆包"),
            ("打开UU加速器吧。", "open_app", "UU加速器"),
            ("打开UU加湿器。", "open_app", "UU加速器"),
            ("打开悠悠远程。", "open_app", "UU远程"),
            ("打开Z code。", "open_app", "ZCode.exe"),
            ("关闭z code的后台。", "close_app", "ZCode.exe"),
        ):
            m = router.route(utterance)
            self.assertIsNotNone(m, f"expected route hit for {utterance!r}")
            self.assertEqual(m.skill_id, expected_skill, utterance)
            self.assertEqual(m.args.get("name"), expected_app, utterance)

    async def test_type_text_confirm_tier_and_honest_result(self) -> None:
        reg = SkillRegistry.from_directory(default_skills_dir())
        skill = reg.get("type_text")
        self.assertIsNotNone(skill)
        self.assertEqual(skill.manifest.tier, "sensitive")

        typed_calls: list[tuple[str, str]] = []

        def ok_typer(text: str, method: str) -> tuple[bool, str, str]:
            typed_calls.append((text, method))
            return True, "clipboard", "ok"

        # 1. 云端来源拒绝确认时绝不执行打字（且 cloud 不可记住）
        async def deny_cb(req: dict[str, Any]) -> tuple[bool, str, bool]:
            self.assertFalse(req["can_remember"])
            self.assertIn("我喜欢你", req["summary"])
            return False, "denied_by_user", False

        disp_deny = SkillDispatcher(reg, confirm_callback=deny_cb, text_typer=ok_typer)
        r_deny = await disp_deny.dispatch("type_text", {"text": "我喜欢你"}, source="cloud")
        self.assertFalse(r_deny.ok)
        self.assertEqual(r_deny.status, "denied_by_user")
        self.assertEqual(typed_calls, [])

        # 2. 用户本地语音指令默认视作同意（无需二次确认），直接执行打字并返回诚实结果
        confirm_called: list[dict[str, Any]] = []

        async def approve_cb(req: dict[str, Any]) -> tuple[bool, str, bool]:
            confirm_called.append(req)
            return True, "ok", False

        disp_ok = SkillDispatcher(reg, confirm_callback=approve_cb, text_typer=ok_typer)
        r_ok = await disp_ok.dispatch("type_text", {"text": "我喜欢你"}, source="local_fastpath")
        self.assertTrue(r_ok.ok)
        self.assertEqual(confirm_called, [])
        self.assertEqual(typed_calls, [("我喜欢你", "auto")])
        self.assertIn("我喜欢你", r_ok.speak)

        # 3. 底层失败（如无聚焦窗口）时必须诚实返回 ok=False
        def fail_typer(text: str, method: str) -> tuple[bool, str, str]:
            return False, "sendinput", "no_focused_window"

        disp_fail = SkillDispatcher(reg, confirm_callback=approve_cb, text_typer=fail_typer)
        r_fail = await disp_fail.dispatch("type_text", {"text": "我喜欢你"}, source="local_fastpath")
        self.assertFalse(r_fail.ok)
        self.assertEqual(r_fail.status, "no_focused_window")
        self.assertIn("没有聚焦", r_fail.speak)


class TestIssue6CloudHybridMandatorySpokenConfirmation(unittest.IsolatedAsyncioTestCase):
    async def test_cloud_hybrid_speaks_cloud_reply_and_falls_back_to_local_cue_sentence_on_failure(self) -> None:
        prompts_seen: list[str] = []

        async def ok_handler(text: str, session_id: str):
            prompts_seen.append(text)
            yield Delta(text="好哒，已经帮你把ZCode打开啦！")
            yield Done(emotion="happy", action=None)

        srv = await BridgeServer(host="127.0.0.1", port=0, generate_reply=ok_handler, require_auth=False).start()
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                zcode_exe = os.path.join(tmpdir, "ZCode.exe")
                with open(zcode_exe, "wb") as f:
                    f.write(b"MZ")
                wl = AppWhitelist.from_config(
                    {"cooldown_sec": 0.0, "apps": {"ZCode.exe": zcode_exe}},
                    popen=PopenRecorder(),
                    check_exists=True,
                )
                reg = SkillRegistry.from_directory(default_skills_dir())
                disp = SkillDispatcher(reg, whitelist=wl, auto_approve_open_local=True)
                tts = FakeTTS()
                player = vs.AudioPlayer(FakeBackend()).start()
                bridge = vs.BridgeClient(f"ws://127.0.0.1:{srv.port}", token="", session_id="hybrid-test")
                svc = vs.VoiceService(
                    asr=FakeASR([]),
                    bridge=bridge,
                    tts=tts,
                    player=player,
                    whitelist=wl,
                    vad=make_vad(),
                    mode="cloud",
                    skill_dispatcher=disp,
                    fast_path_cue_mode="beep",
                )
                try:
                    # 1. 云端正常：本地执行后强制通过云端流式语音确认
                    res = await svc.reply("打开Z code。")
                    self.assertTrue(res["ok"])
                    self.assertTrue(res["hybrid_cloud"])
                    self.assertTrue(res["cloud_replied"])
                    self.assertTrue(res["spoken_confirmation"])
                    self.assertFalse(res["fallback_local_cue"])
                    self.assertTrue(any("ZCode打开啦" in s for s in tts.calls))
                    self.assertEqual(len(prompts_seen), 1)
                finally:
                    await bridge.close()
                    player.close()
        finally:
            await srv.stop()

        # 2. 云端失败场景：即使 fast_path_cue_mode == "beep"，也必须用 TTS 说出本地提示句
        class FailingCloudClient:
            async def chat(self, text: str):
                raise vs.BridgeError("network", "cloud unreachable")
                yield  # pragma: no cover

        with tempfile.TemporaryDirectory() as tmpdir:
            zcode_exe = os.path.join(tmpdir, "ZCode.exe")
            with open(zcode_exe, "wb") as f:
                f.write(b"MZ")
            wl = AppWhitelist.from_config(
                {"cooldown_sec": 0.0, "apps": {"ZCode.exe": zcode_exe}},
                popen=PopenRecorder(),
                check_exists=True,
            )
            reg = SkillRegistry.from_directory(default_skills_dir())
            disp = SkillDispatcher(reg, whitelist=wl, auto_approve_open_local=True)
            tts_fail = FakeTTS()
            player = vs.AudioPlayer(FakeBackend()).start()
            svc = vs.VoiceService(
                asr=FakeASR([]),
                bridge=FailingCloudClient(),  # type: ignore[arg-type]
                tts=tts_fail,
                player=player,
                whitelist=wl,
                vad=make_vad(),
                mode="cloud",
                skill_dispatcher=disp,
                fast_path_cue_mode="beep",
            )
            try:
                res = await svc.reply("打开Z code。")
                self.assertTrue(res["ok"])
                self.assertTrue(res["hybrid_cloud"])
                self.assertFalse(res["cloud_replied"])
                self.assertTrue(res["fallback_local_cue"])
                self.assertTrue(res["spoken_confirmation"])
                self.assertGreaterEqual(len(tts_fail.calls), 1, "must speak local cue sentence when cloud fails")
                self.assertTrue(any("ZCode.exe" in s for s in tts_fail.calls))
            finally:
                player.close()


class TestThreeUserReportedFixes(unittest.TestCase):
    def test_lnk_gbk_chinese_path_and_dereferenced_exe_shortcut_name_lookup(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node runtime not available")

        with tempfile.TemporaryDirectory() as tmpdir:
            js = r"""
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const scanner = require(path.join(process.env.PET_SHELL_DIR, "shortcut-scanner.js"));

(async () => {
  const root = process.env.PET_TEST_TMP;
  const desktopDir = path.join(root, "Desktop");
  const appDir = path.join(root, "QuarkCloudDrive");
  fs.mkdirSync(desktopDir, { recursive: true });
  fs.mkdirSync(appDir, { recursive: true });

  const targetExe = path.join(appDir, "quark_cloud_drive.exe");
  const lnkFile = path.join(desktopDir, "夸克网盘.lnk");
  fs.writeFileSync(targetExe, "MZ");
  fs.writeFileSync(lnkFile, "stub");

  const fakeReadLink = (p) => {
    if (p === lnkFile) return { target: targetExe, args: "", cwd: appDir };
    throw new Error("unexpected lnk");
  };

  // 1. 直接选 .lnk -> 解析目标 exe 且名称来自快捷方式
  const r1 = await scanner.resolvePickedAppFiles([lnkFile], {
    readShortcutLink: fakeReadLink,
    checkExists: true,
    resolveShortcutNames: true,
    shortcutRoots: [{ dir: desktopDir, source: "desktop" }],
  });
  assert.strictEqual(r1.items.length, 1);
  assert.strictEqual(r1.items[0].name, "夸克网盘");
  assert.strictEqual(r1.items[0].path, targetExe);

  // 2. 模拟 Windows 文件选择器自动解引用返回 .exe -> 反查桌面快捷方式还原友好名称
  const r2 = await scanner.resolvePickedAppFiles([targetExe], {
    readShortcutLink: fakeReadLink,
    checkExists: true,
    resolveShortcutNames: true,
    shortcutRoots: [{ dir: desktopDir, source: "desktop" }],
  });
  assert.strictEqual(r2.items.length, 1);
  assert.strictEqual(r2.items[0].name, "夸克网盘");
  assert.strictEqual(r2.items[0].path, targetExe);
  assert.strictEqual(r2.items[0].source, "picker_lnk_resolved");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
            env = dict(os.environ, PET_SHELL_DIR=SHELL_DIR, PET_TEST_TMP=tmpdir)
            res = subprocess.run([node, "-e", js], env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(res.returncode, 0, f"node failed:\n{res.stderr}\n{res.stdout}")

    def test_motion_menu_loop_toggle_and_all_suitable_motions_auto_rotate(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node runtime not available")

        js = r"""
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const fsm = require(path.join(process.env.PET_SHELL_DIR, "web", "animation-state-machine.js"));

const manifest = JSON.parse(
  fs.readFileSync(path.join(process.env.PET_SHELL_DIR, "web", "motions", "sample", "manifest.json"), "utf8")
);
let now = 10000;
const timers = new Map();
let tid = 1;
let seed = 7;
const rng = () => {
  seed = (seed * 16807) % 2147483647;
  return (seed - 1) / 2147483646;
};
const sm = fsm.createAnimationStateMachine({
  now: () => now,
  rng,
  setTimer: (fn, ms) => {
    const id = tid++;
    timers.set(id, { fn, ms });
    return id;
  },
  clearTimer: (id) => timers.delete(id),
});
sm.setMotionPack({
  ok: true,
  defaultCrossfadeMs: manifest.default_crossfade_ms,
  idleRotateMs: manifest.idle_rotate_ms,
  clips: manifest.clips.map((c) => Object.assign({}, c, { durationMs: c.duration_ms, cooldownMs: c.cooldown_ms })),
});
sm.setOnline(true);

const pool = sm.getAutoRotateClips();
assert.ok(pool.length >= 10, `expected >=10 suitable clips in auto rotate pool, got ${pool.length}`);
assert.ok(!pool.some((c) => c.id === "interact_drag_01"), "drag clip must not be in auto rotate pool");
assert.ok(!pool.some((c) => c.id === "listening_focus_01"), "listening clip must not be in auto rotate pool");

sm.clearManualClip();
const seen = new Set([sm.getSnapshot().clip.id]);
for (let i = 0; i < 30; i += 1) {
  const entry = Array.from(timers.values())[0];
  assert.ok(entry, "auto rotate must stay armed");
  timers.clear();
  now += entry.ms + 1000;
  entry.fn();
  seen.add(sm.getSnapshot().clip.id);
}
assert.ok(seen.size >= 8, `auto rotate should cover diverse motions, got ${seen.size}`);

// 循环开关可以强制让原本非循环的动作循环，也可以取消循环后自动恢复轮播
sm.setManualLoop(true);
const dLoop = sm.playClipById("emotion_happy_01");
assert.strictEqual(dLoop.loop, true);
assert.strictEqual(timers.size, 0);
const dSingle = sm.setManualLoop(false);
assert.strictEqual(dSingle.loop, false);
assert.strictEqual(timers.size, 1);
sm.destroy();
"""
        env = dict(os.environ, PET_SHELL_DIR=SHELL_DIR)
        res = subprocess.run([node, "-e", js], env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(res.returncode, 0, f"node failed:\n{res.stderr}\n{res.stdout}")

        with open(os.path.join(SHELL_DIR, "web", "app.js"), "r", encoding="utf-8") as f:
            app_js = f.read()
        self.assertIn("motion-menu-hint", app_js)
        self.assertIn("toggle-motion-loop", app_js)
        self.assertIn("全动作随机", app_js)

    def test_resize_slider_no_feedback_loop_and_scale_logging(self) -> None:
        with open(os.path.join(SHELL_DIR, "web", "app.js"), "r", encoding="utf-8") as f:
            app_js = f.read()
        with open(os.path.join(SHELL_DIR, "setup.html"), "r", encoding="utf-8") as f:
            setup_html = f.read()
        with open(os.path.join(SHELL_DIR, "main.js"), "r", encoding="utf-8") as f:
            main_js = f.read()

        # 右键菜单滑块：松手提交，拖动期间不改窗口 bounds
        self.assertIn("commitSliderScale", app_js)
        self.assertIn("isSliderPointerActive", app_js)
        # 设置窗口滑块：防抖实时预览 + 松手持久化
        self.assertIn("scalePreviewTimer", setup_html)
        # 主进程缩放日志
        self.assertIn('"scale-save"', main_js)


if __name__ == "__main__":
    unittest.main()
