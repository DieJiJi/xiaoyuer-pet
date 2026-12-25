# test_local_immediate_skills.py
"""
全技能（含 type_text）本地立即执行与时序日志审计测试：
1. 审计 skills/ 下全部内置技能均被 local_router 本地快路径覆盖（无漏网之鱼）；
2. 验证 type_text 在 local / cloud / deepseek 三种模式下均先本地立即执行、
   绝不等待 LLM 思考，云端回复在本地执行完成后延迟返回且禁止重复执行；
3. 验证全部 9 个内置技能遵循同一原则（t_local_exec < t_llm_start），
   并输出完整结构化时序日志（local_immediate_exec / latency_profile）。
"""
from __future__ import annotations

import asyncio
import logging
import os
import tempfile
import time
import unittest
from typing import Any

import voice_service as vs
from local_router import LocalFastPathRouter
from skill_runtime import SkillDispatcher, SkillRegistry, default_skills_dir
from test_voice import FakeASR, FakeBackend, FakeTTS, PopenRecorder, make_vad
from whitelist import AppWhitelist, ProcessRecord


class _SlowLLMClient:
    """模拟慢速云端 Bridge 或 DeepSeek 客户端，记录精确调用时间戳与延迟首字。"""

    def __init__(
        self,
        *,
        think_delay_sec: float = 0.15,
        reply_text: str = "好哒，小鱼儿已经收到啦！",
        emit_duplicate_skill: dict[str, Any] | None = None,
    ) -> None:
        self.think_delay_sec = think_delay_sec
        self.reply_text = reply_text
        self.emit_duplicate_skill = emit_duplicate_skill
        self.calls: list[dict[str, Any]] = []

    async def chat(self, text: str):
        call_ts = time.perf_counter()
        entry: dict[str, Any] = {
            "text": text,
            "start_ts": call_ts,
            "first_delta_ts": 0.0,
            "done_ts": 0.0,
        }
        self.calls.append(entry)
        await asyncio.sleep(self.think_delay_sec)
        entry["first_delta_ts"] = time.perf_counter()
        yield {"type": "delta", "text": self.reply_text}
        entry["done_ts"] = time.perf_counter()
        done: dict[str, Any] = {"type": "done", "emotion": "happy", "action": None}
        if self.emit_duplicate_skill is not None:
            done["skill"] = dict(self.emit_duplicate_skill)
        yield done


class _FakeProcessController:
    def __init__(self, procs: list[ProcessRecord]) -> None:
        self._procs = list(procs)
        self.focused: list[set[int]] = []
        self.minimized: list[set[int]] = []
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
        self.minimized.append(set(pids))
        return 1 if pids else 0


class _LogCollector(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


class TestAllSkillsRouterAudit(unittest.TestCase):
    """审计：skills/ 下每一个已启用的内置技能都必须有本地快路径路由覆盖。"""

    def test_every_builtin_skill_has_local_fastpath_route(self) -> None:
        reg = SkillRegistry.from_directory(default_skills_dir())
        all_skill_ids = sorted(m.id for m in reg.list_manifests())
        self.assertGreaterEqual(len(all_skill_ids), 9)

        wl = AppWhitelist.from_config(
            {
                "cooldown_sec": 0.0,
                "apps": {
                    "记事本": r"C:\Windows\System32\notepad.exe",
                    "ZCode.exe": r"D:\Apps\ZCode\ZCode.exe",
                },
                "aliases": {"notepad": "记事本"},
            },
            check_exists=False,
        )
        router = LocalFastPathRouter(wl)

        sample_utterances: dict[str, list[str]] = {
            "type_text": [
                "在此见面输入我喜欢你。",
                "在z code里面输入我喜欢你。",
                "在记事本输入你好世界",
                "帮我打个字今天天气怎么样？",
                "把测试内容输入进去",
                "我想在这里输入hello world",
            ],
            "system_info": [
                "系统状态",
                "查看电脑状态",
                "还有多少电？",
                "查看电量",
                "CPU负载多少？",
            ],
            "tell_time": [
                "现在几点了？",
                "今天星期几",
                "查看时间",
                "报下时",
            ],
            "media_control": [
                "音量大一点",
                "大声点",
                "小声点",
                "静音",
                "下一首",
                "换首歌",
                "暂停播放",
            ],
            "open_app": ["打开记事本", "打开Z code"],
            "close_app": ["关闭记事本", "关闭z code后台"],
            "focus_app": ["切换到记事本"],
            "minimize_app": ["最小化记事本"],
        }

        # play_motion 已从自动技能路由中移除，其余功能性内置技能均应具备本地快路径路由
        expected_auto_routed = set(all_skill_ids) - {"play_motion"}
        self.assertEqual(expected_auto_routed, set(sample_utterances.keys()))

        for skill_id, phrases in sample_utterances.items():
            for phrase in phrases:
                m = router.route(phrase)
                self.assertIsNotNone(m, f"skill={skill_id} phrase={phrase!r} missed local_router!")
                self.assertEqual(m.skill_id, skill_id, f"phrase={phrase!r} routed to {m.skill_id}")

        # play_motion / stretch 不再由语音自动触发
        for motion_phrase in ("伸个懒腰", "做个动作", "表演一下", "开心跳"):
            self.assertIsNone(router.route(motion_phrase), f"play_motion must not auto-route {motion_phrase!r}")

        # 否定句和纯疑问句绝不误触发 type_text
        for neg in ("别输入我喜欢你", "不要打字", "怎么输入我喜欢你？", "你会打字吗？", "为什么不能输入？"):
            self.assertIsNone(router.route(neg), f"should not route {neg!r}")


class TestLocalImmediateExecutionAndTiming(unittest.IsolatedAsyncioTestCase):
    """验证 type_text 及全部内置技能在 local / cloud / deepseek 三模式下的本地立即执行与日志计时。"""

    def _build_env(self, tmpdir: str, *, mode: str, think_delay_sec: float = 0.2):
        notepad_exe = os.path.join(tmpdir, "notepad.exe")
        with open(notepad_exe, "wb") as f:
            f.write(b"MZ")

        proc_ctrl = _FakeProcessController([
            ProcessRecord(pid=5555, ppid=100, exe_name="notepad.exe", exe_path=notepad_exe),
        ])
        popen = PopenRecorder()
        wl = AppWhitelist.from_config(
            {
                "cooldown_sec": 0.0,
                "apps": {"记事本": notepad_exe},
                "aliases": {"notepad": "记事本"},
            },
            popen=popen,
            check_exists=True,
            process_controller=proc_ctrl,
        )

        exec_events: list[tuple[str, float]] = []

        def fake_typer(text: str, method: str) -> tuple[bool, str, str]:
            exec_events.append(("type_text", time.perf_counter()))
            return True, "clipboard", "ok"

        def fake_motion(*, clip_id: str | None = None, state: str | None = None) -> None:
            exec_events.append(("play_motion", time.perf_counter()))

        def fake_key_sender(vk: int, steps: int) -> bool:
            exec_events.append(("media_control", time.perf_counter()))
            return True

        async def fast_approve(req: dict[str, Any]) -> tuple[bool, str, bool]:
            return True, "ok", False

        reg = SkillRegistry.from_directory(default_skills_dir())
        disp = SkillDispatcher(
            reg,
            whitelist=wl,
            trigger_motion=fake_motion,
            key_sender=fake_key_sender,
            text_typer=fake_typer,
            confirm_callback=fast_approve,
            auto_approve_open_local=True,
        )
        # 在结果回调中统一记录每个技能的本地完成时间戳
        skill_done_events: list[tuple[str, float]] = []

        llm_client = _SlowLLMClient(
            think_delay_sec=think_delay_sec,
            reply_text="好哒，已经帮你搞定啦！",
            emit_duplicate_skill={"skill_id": "type_text", "args": {"text": "重复内容"}},
        )
        tts = FakeTTS()
        player = vs.AudioPlayer(FakeBackend()).start()
        svc = vs.VoiceService(
            asr=FakeASR([]),
            bridge=llm_client if mode == "cloud" else None,  # type: ignore[arg-type]
            deepseek=llm_client if mode == "deepseek" else None,  # type: ignore[arg-type]
            tts=tts,
            player=player,
            whitelist=wl,
            vad=make_vad(),
            mode=mode,
            skill_dispatcher=disp,
            on_skill_result=lambda r: skill_done_events.append((r.skill_id, time.perf_counter())),
            fast_path_cue_mode="beep",
        )
        return svc, player, llm_client, exec_events, skill_done_events, disp

    async def test_type_text_local_immediate_in_all_modes_with_timing_logs(self) -> None:
        think_delay = 0.22
        voice_logger = logging.getLogger("voice")
        collector = _LogCollector()
        voice_logger.addHandler(collector)
        try:
            for mode in ("local", "cloud", "deepseek"):
                collector.messages.clear()
                with tempfile.TemporaryDirectory() as tmpdir:
                    svc, player, llm, exec_events, skill_done, _disp = self._build_env(
                        tmpdir, mode=mode, think_delay_sec=think_delay
                    )
                    try:
                        t0 = time.perf_counter()
                        res = await svc.reply("在此见面输入我喜欢你。")
                        self.assertIsNotNone(res)
                        self.assertTrue(res["ok"], f"mode={mode} res={res}")
                        self.assertEqual(res["skill_id"], "type_text")

                        # type_text 仅执行 1 次（绝不被云端重复触发）
                        tt_execs = [ts for sid, ts in exec_events if sid == "type_text"]
                        self.assertEqual(len(tt_execs), 1, f"mode={mode} expected 1 type_text exec")
                        local_exec_ts = tt_execs[0]
                        local_elapsed_ms = (local_exec_ts - t0) * 1000.0
                        # 绝不等待 220ms 的 LLM 思考
                        self.assertLess(
                            local_elapsed_ms,
                            think_delay * 1000.0 * 0.6,
                            f"mode={mode}: type_text took {local_elapsed_ms:.1f}ms, waited for LLM!",
                        )

                        lat = res["latency"]
                        self.assertEqual(lat["mode"], mode)
                        self.assertGreater(lat["local_done_ms"], 0.0)

                        if mode == "local":
                            self.assertEqual(len(llm.calls), 0)
                            self.assertEqual(lat["cloud_start_ms"], 0.0)
                        else:
                            self.assertTrue(res["hybrid_cloud"])
                            self.assertTrue(res["local_executed_before_cloud"])
                            self.assertTrue(res["cloud_replied"])
                            self.assertEqual(len(llm.calls), 1)
                            llm_start_ts = llm.calls[0]["start_ts"]
                            llm_first_delta_ts = llm.calls[0]["first_delta_ts"]
                            # 严格时序：本地执行完成 < 云端请求发起 < 云端首个回复到达
                            self.assertLess(
                                local_exec_ts,
                                llm_start_ts,
                                f"mode={mode}: type_text must execute BEFORE LLM call",
                            )
                            self.assertLess(llm_start_ts, llm_first_delta_ts)
                            self.assertLessEqual(lat["local_done_ms"], lat["cloud_start_ms"] + 0.5)
                            self.assertGreaterEqual(lat["bridge_first_delta_ms"], think_delay * 1000.0 * 0.8)

                            # 验证结构化时序日志
                            self.assertTrue(
                                any(
                                    "local_immediate_exec" in m
                                    and f"mode={mode}" in m
                                    and "skill=type_text" in m
                                    for m in collector.messages
                                ),
                                f"mode={mode} missing local_immediate_exec log: {collector.messages}",
                            )
                            self.assertTrue(
                                any(
                                    "latency_profile" in m
                                    and f"mode={mode}" in m
                                    and "path=cloud_hybrid" in m
                                    and "local_done_ms=" in m
                                    and "cloud_start_ms=" in m
                                    for m in collector.messages
                                ),
                                f"mode={mode} missing latency_profile timing log",
                            )
                    finally:
                        player.close()
        finally:
            voice_logger.removeHandler(collector)

    async def test_all_nine_skills_execute_locally_before_llm_in_cloud_and_deepseek(self) -> None:
        think_delay = 0.14
        skill_phrases: list[tuple[str, str]] = [
            ("type_text", "输入测试文本"),
            ("open_app", "打开记事本"),
            ("focus_app", "切换到记事本"),
            ("minimize_app", "最小化记事本"),
            ("close_app", "关闭记事本"),
            ("media_control", "音量大一点"),
            ("tell_time", "现在几点了"),
            ("system_info", "查看电量"),
        ]

        for mode in ("local", "cloud", "deepseek"):
            for expected_skill, phrase in skill_phrases:
                with self.subTest(mode=mode, skill=expected_skill):
                    with tempfile.TemporaryDirectory() as tmpdir:
                        svc, player, llm, _exec_events, skill_done, _disp = self._build_env(
                            tmpdir, mode=mode, think_delay_sec=think_delay
                        )
                        try:
                            res = await svc.reply(phrase)
                            self.assertIsNotNone(res)
                            self.assertTrue(res["ok"], f"mode={mode} skill={expected_skill} res={res}")
                            self.assertEqual(res["skill_id"], expected_skill)

                            hits = [ts for sid, ts in skill_done if sid == expected_skill]
                            self.assertEqual(len(hits), 1, f"expected exactly 1 local exec for {expected_skill}")
                            local_done_ts = hits[0]

                            if mode == "local":
                                self.assertEqual(len(llm.calls), 0)
                            else:
                                self.assertEqual(len(llm.calls), 1)
                                llm_start_ts = llm.calls[0]["start_ts"]
                                self.assertLess(
                                    local_done_ts,
                                    llm_start_ts,
                                    f"mode={mode} skill={expected_skill}: local exec must finish BEFORE LLM starts",
                                )
                                self.assertTrue(res["local_executed_before_cloud"])
                                self.assertLessEqual(
                                    res["latency"]["local_done_ms"],
                                    res["latency"]["cloud_start_ms"] + 0.5,
                                )
                        finally:
                            player.close()


if __name__ == "__main__":
    unittest.main()
