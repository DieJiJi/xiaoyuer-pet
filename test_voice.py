# test_voice.py
"""
包2 本地语音链路 Mock 测试：无需麦克风 / GPU / 外网 / sounddevice。
所有网络只发生在 127.0.0.1 的本地 mock 服务上。

运行：python -m unittest -v test_voice
"""
from __future__ import annotations

import asyncio
import contextlib
import http.server
import json
import math
import os
import re
import secrets
import subprocess
import tempfile
import threading
import time
import unittest
from typing import Any

import numpy as np

import voice_service as vs
from bridge_server import BridgeServer, Delta, Done
from whitelist import AppWhitelist, validate_exe_path

HERE = os.path.dirname(os.path.abspath(__file__))
SR = 16000
FRAME_MS = 30


# ---------------------------------------------------------------- 工具

def silence(ms: int, amp: float = 30.0, seed: int = 0) -> bytes:
    rng = np.random.default_rng(seed)
    n = SR * ms // 1000
    return (rng.normal(0, amp, n)).clip(-32768, 32767).astype("<i2").tobytes()


def tone(ms: int, amp: float = 6000.0, freq: float = 220.0) -> bytes:
    n = SR * ms // 1000
    t = np.arange(n) / SR
    return (amp * np.sin(2 * math.pi * freq * t)).astype("<i2").tobytes()


def make_vad(**kw: Any) -> vs.EnergyVAD:
    params = dict(sample_rate=SR, frame_ms=FRAME_MS, start_ms=150, end_silence_ms=600,
                  preroll_ms=300, max_segment_ms=20000)
    params.update(kw)
    return vs.EnergyVAD(**params)


def segments(vad: vs.EnergyVAD, pcm: bytes, chunk: int | None = None) -> list[dict[str, Any]]:
    """把事件流组装成段：[{audio, duration_ms, forced}]"""
    out: list[dict[str, Any]] = []
    cur: list[bytes] | None = None
    chunk = chunk or vad.frame_bytes
    for off in range(0, len(pcm), chunk):
        for ev in vad.process(pcm[off:off + chunk]):
            if ev.kind == "start":
                cur = [ev.data]
            elif ev.kind == "audio":
                assert cur is not None
                cur.append(ev.data)
            elif ev.kind == "end":
                assert cur is not None
                out.append({"audio": b"".join(cur), "duration_ms": ev.duration_ms, "forced": ev.forced})
                cur = None
    return out


def wav_of(text: str, ms: int = 120) -> bytes:
    return vs.pcm_to_wav(tone(ms, 2000), 32000 if False else SR)


class FakeBackend(vs.OutputBackend):
    """模拟扬声器：每 10ms 检查一次 stop_event。"""

    def __init__(self, chunk_delay: float = 0.0) -> None:
        self.chunk_delay = float(chunk_delay)
        self.played: list[int] = []
        self.interrupted = 0

    def play(self, samples, sample_rate, stop_event, on_level) -> None:
        dur = len(samples) / sample_rate
        end = time.monotonic() + max(dur, self.chunk_delay)
        step = min(0.01, dur) if dur > 0 else 0.01
        while time.monotonic() < end:
            if stop_event.is_set():
                self.interrupted += 1
                return
            time.sleep(step)
        self.played.append(len(samples))


class FakeTTS:
    def __init__(self, delay: float = 0.0, audio_ms: int = 60) -> None:
        self.delay = delay
        self.audio_ms = audio_ms
        self.calls: list[str] = []

    async def synthesize_async(self, text: str) -> bytes:
        self.calls.append(text)
        if self.delay:
            await asyncio.sleep(self.delay)
        return vs.pcm_to_wav(tone(self.audio_ms, 1000), SR)


class FakeProc:
    pid = 4242


class PopenRecorder:
    def __init__(self, exc: Exception | None = None) -> None:
        self.calls: list[tuple[Any, dict[str, Any]]] = []
        self.exc = exc

    def __call__(self, argv: Any, **kwargs: Any) -> FakeProc:
        self.calls.append((argv, kwargs))
        if self.exc:
            raise self.exc
        return FakeProc()


class LocalHTTP:
    """127.0.0.1 上的一次性 mock HTTP 服务。handler(method, path, headers, body) -> (status, ctype, bytes)"""

    def __init__(self, handler) -> None:
        outer = self
        self.requests: list[dict[str, Any]] = []

        class H(http.server.BaseHTTPRequestHandler):
            def _do(self) -> None:
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                outer.requests.append({"method": self.command, "path": self.path,
                                       "headers": dict(self.headers), "body": body})
                status, ctype, data = handler(self.command, self.path, self.headers, body)
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = _do

            def log_message(self, *a: Any) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> "LocalHTTP":
        self.thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.server.shutdown()
        self.server.server_close()


# ---------------------------------------------------------------- VAD

class TestVAD(unittest.TestCase):
    def test_single_utterance(self) -> None:
        vad = make_vad()
        segs = segments(vad, silence(1000) + tone(1000) + silence(1000))
        self.assertEqual(len(segs), 1)
        self.assertFalse(segs[0]["forced"])
        self.assertAlmostEqual(segs[0]["duration_ms"], 1000, delta=200)
        # 段内包含完整语音（含预录），长度至少为语音时长
        self.assertGreaterEqual(len(segs[0]["audio"]), SR * 2 * 1000 // 1000)

    def test_two_utterances_and_short_gap_merge(self) -> None:
        segs = segments(make_vad(), silence(500) + tone(600) + silence(1200) + tone(600) + silence(1000))
        self.assertEqual(len(segs), 2)
        segs = segments(make_vad(), silence(500) + tone(600) + silence(300) + tone(600) + silence(1000))
        self.assertEqual(len(segs), 1, "gap shorter than end_silence_ms must not split")

    def test_click_is_ignored(self) -> None:
        self.assertEqual(segments(make_vad(), silence(500) + tone(60) + silence(1000)), [])

    def test_silence_only_and_noise_floor_adapts(self) -> None:
        vad = make_vad(initial_noise_rms=1000)
        self.assertEqual(segments(vad, silence(2000, amp=50)), [])
        self.assertLess(vad.noise_rms, 500)

    def test_max_segment_forced(self) -> None:
        segs = segments(make_vad(max_segment_ms=1000), silence(300) + tone(2500) + silence(1000))
        self.assertGreaterEqual(len(segs), 2)
        self.assertTrue(segs[0]["forced"])

    def test_unaligned_chunks_same_result(self) -> None:
        pcm = silence(500) + tone(700) + silence(900)
        a = segments(make_vad(), pcm)
        b = segments(make_vad(), pcm, chunk=1234)
        self.assertEqual(len(a), len(b))
        self.assertEqual(a[0]["audio"], b[0]["audio"])

    def test_boost_raises_threshold(self) -> None:
        pcm = silence(300) + tone(800, amp=1500) + silence(900)
        self.assertEqual(len(segments(make_vad(), pcm)), 1)
        vad = make_vad()
        vad.boost = 4.0
        self.assertEqual(segments(vad, pcm), [])


# ---------------------------------------------------------------- 切句

def split_stream(chunks: list[str], **kw: Any) -> list[str]:
    sp = vs.SentenceSplitter(**kw)
    out: list[str] = []
    for c in chunks:
        out += sp.feed(c)
    return out + sp.flush()


class TestSplitter(unittest.TestCase):
    def test_streaming_cut(self) -> None:
        sp = vs.SentenceSplitter()
        self.assertEqual(sp.feed("你好呀主人！今天"), ["你好呀主人！"])  # 首句立刻出
        self.assertEqual(sp.feed("天气不错。我们"), ["今天天气不错。"])
        self.assertEqual(sp.feed("去公园吧"), [])
        self.assertEqual(sp.flush(), ["我们去公园吧"])

    def test_short_piece_merges(self) -> None:
        self.assertEqual(split_stream(["嗯。", "好的，我马上来。"]), ["嗯。好的，我马上来。"])

    def test_decimal_and_english(self) -> None:
        self.assertEqual(split_stream(["圆周率约等于3.14，记住了吗？"]), ["圆周率约等于3.14，记住了吗？"])
        self.assertEqual(split_stream(["Hello there. How are you?"]), ["Hello there.", "How are you?"])

    def test_closing_quote_and_ellipsis(self) -> None:
        self.assertEqual(split_stream(["她说“好的。”然后走了……", "嗯嗯"]),
                         ["她说“好的。”", "然后走了……", "嗯嗯"])

    def test_soft_split_long_text(self) -> None:
        text = "今天我们先去超市买点水果和零食，然后再去公园散步晒太阳，最后回家一起做晚饭看电视"
        out = split_stream([text], soft_max_chars=20, hard_max_chars=40)
        self.assertGreater(len(out), 1)
        self.assertEqual("".join(out), text)
        self.assertTrue(all(len(s) <= 40 for s in out))

    def test_punct_only_dropped(self) -> None:
        self.assertEqual(split_stream(["！！", "。。。"]), [])

    def test_clean_for_tts(self) -> None:
        self.assertEqual(vs.clean_for_tts("（摸摸头）乖啦~"), "乖啦~")
        self.assertEqual(vs.clean_for_tts("*笑*"), "")
        self.assertEqual(vs.clean_for_tts("（笑）", strip_brackets=False), "（笑）")

    def test_tts_sanitizer_strips_kaomoji_emoji_and_keeps_chinese_punct(self) -> None:
        # 复现真实日志中的 GBK 编码失败案例：截断的 (\u30fb_\u30fb; 与完整 (・_・;)
        samples = [
            "你这话怎么中英混着来啊，是“怎么游泳”的意思吗 (\u30fb_\u30fb;",
            "这个嘛，我还真没听你正经跟我说过你的名字 (・_・;)",
            "好耶！今天超开心😊🎉✨♪",
            "呜呜呜 QAQ 别这样 >_<",
            "没问题，交给我吧！……嗯，放心。",
        ]
        for raw in samples:
            cleaned = vs.sanitize_for_tts(raw)
            self.assertTrue(cleaned, f"should not drop whole sentence: {raw!r}")
            # 必须能被 GBK 无错编码，避免 GPT-SoVITS HTTP 400
            cleaned.encode("gbk")
            self.assertNotIn("\u30fb", cleaned)
            self.assertNotIn("😊", cleaned)
            self.assertNotIn("QAQ", cleaned)

        # 确认中文标点保留
        res = vs.sanitize_for_tts("知道你是主人，但名字这东西，你还真没告诉过我呀 (\u30fb_\u30fb;")
        self.assertEqual(res, "知道你是主人，但名字这东西，你还真没告诉过我呀")
        res2 = vs.sanitize_for_tts("问这个干嘛，你根本不会游啊……")
        self.assertEqual(res2, "问这个干嘛，你根本不会游啊……")
        # 纯颜文字/表情应安全返回空串跳过
        self.assertEqual(vs.sanitize_for_tts("(・_・;) 😊✨"), "")

    def test_splitter_does_not_break_inside_kaomoji_parens(self) -> None:
        out = split_stream(["知道你是主人，但名字你还真没告诉过我呀 (・_・;) 要不现在说一声？"])
        self.assertEqual(len(out), 1)
        cleaned = vs.sanitize_for_tts(out[0])
        cleaned.encode("gbk")
        self.assertIn("知道你是主人", cleaned)
        self.assertIn("要不现在说一声？", cleaned)
        self.assertNotIn("\u30fb", cleaned)


class TestEmotionInference(unittest.TestCase):
    def test_infer_all_emotions_from_text(self) -> None:
        self.assertEqual(vs.infer_emotion_from_text("哈哈，今天真开心呀~"), "happy")
        self.assertEqual(vs.infer_emotion_from_text("太棒了！好耶！！冲呀！"), "excited")
        self.assertEqual(vs.infer_emotion_from_text("呜呜，对不起，我好难过 QAQ"), "sad")
        self.assertEqual(vs.infer_emotion_from_text("好困呀，打哈欠，晚安啦 zzz"), "sleepy")
        self.assertEqual(vs.infer_emotion_from_text("才不是呢！别夸我，怪不好意思的 >///<"), "shy")
        self.assertEqual(vs.infer_emotion_from_text("现在是下午三点。"), "calm")

    def test_resolve_reply_emotion_respects_non_calm_meta_and_falls_back_on_calm(self) -> None:
        # 云端明确给出非 calm 情绪时直接保留
        self.assertEqual(vs.resolve_reply_emotion("sad", "哈哈太棒了"), "sad")
        self.assertEqual(vs.resolve_reply_emotion("shy", "现在是下午三点。"), "shy")
        # 云端给 calm 或缺失/非法时，从回复文本回退推断
        self.assertEqual(vs.resolve_reply_emotion("calm", "哈哈，今天太好了！"), "happy")
        self.assertEqual(vs.resolve_reply_emotion(None, "好困呀，早点睡觉晚安"), "sleepy")
        self.assertEqual(vs.resolve_reply_emotion("unknown", "别这样，害羞死了///"), "shy")
        self.assertEqual(vs.resolve_reply_emotion("calm", "现在是下午三点。"), "calm")


# ---------------------------------------------------------------- 白名单

class TestWhitelist(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.exe = os.path.join(self.tmp.name, "FakeApp.exe")
        self.cmd = os.path.join(self.tmp.name, "cmd.exe")
        self.bat = os.path.join(self.tmp.name, "evil.bat")
        for p in (self.exe, self.cmd, self.bat):
            with open(p, "wb") as f:
                f.write(b"MZ")
        self.popen = PopenRecorder()
        self.clock_t = 100.0
        self.wl = AppWhitelist.from_config({
            "cooldown_sec": 3,
            "apps": {
                "Fake App": {"path": self.exe, "args": ["--quiet"]},
                "命令行": self.cmd,
                "脚本": self.bat,
                "相对": "fake.exe",
                "不存在": os.path.join(self.tmp.name, "missing.exe"),
                "注入": self.exe + "\" & calc",
            },
            "aliases": {"假应用": "fake app", "坏别名": "不存在"},
        }, popen=self.popen, clock=lambda: self.clock_t)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_only_valid_entries_loaded(self) -> None:
        self.assertEqual(self.wl.names(), ["Fake App"])

    def test_accept_case_space_insensitive_and_alias(self) -> None:
        r = self.wl.open_app("  fakeAPP ")
        self.assertTrue(r.ok, r)
        self.assertEqual(r.pid, 4242)
        argv, kw = self.popen.calls[0]
        self.assertEqual(argv, [self.exe, "--quiet"])
        self.assertIs(kw["shell"], False)
        self.clock_t += 10
        self.assertTrue(self.wl.execute_action({"type": "open_app", "name": "假应用"}).ok)

    def test_reject(self) -> None:
        for name in ("命令行", "脚本", "相对", "不存在", "注入", "坏别名", "notepad", "", None, 123, "x" * 200):
            r = self.wl.open_app(name)
            self.assertFalse(r.ok, name)
            self.assertEqual(r.reason, "not_whitelisted")
        self.assertEqual(self.popen.calls, [])

    def test_reject_bad_actions(self) -> None:
        self.assertEqual(self.wl.execute_action({"type": "run_shell", "name": "Fake App"}).reason,
                         "unsupported_action")
        self.assertEqual(self.wl.execute_action("open_app").reason, "bad_action")
        self.assertEqual(self.popen.calls, [])

    def test_cooldown(self) -> None:
        self.assertTrue(self.wl.open_app("fake app").ok)
        self.assertEqual(self.wl.open_app("fake app").reason, "cooldown")
        self.clock_t += 5
        self.assertTrue(self.wl.open_app("fake app").ok)

    def test_file_removed_after_load(self) -> None:
        os.remove(self.exe)
        r = self.wl.open_app("fake app")
        self.assertFalse(r.ok)
        self.assertTrue(r.reason.startswith("invalid_path"))

    def test_launch_failure_handled(self) -> None:
        wl = AppWhitelist.from_config({"apps": {"a": self.exe}}, popen=PopenRecorder(OSError("boom")))
        r = wl.open_app("a")
        self.assertFalse(r.ok)
        self.assertIn("launch_failed", r.reason)

    def test_validate_path(self) -> None:
        self.assertIsNone(validate_exe_path(self.exe))
        self.assertIn("deny", validate_exe_path(r"C:\Windows\System32\WindowsPowerShell\v1.0\PowerShell.EXE",
                                                check_exists=False))
        self.assertIn(".exe", validate_exe_path(r"C:\x\a.lnk", check_exists=False))

    def test_no_shell_true_in_source(self) -> None:
        with open(os.path.join(HERE, "whitelist.py"), encoding="utf-8") as f:
            self.assertNotIn("shell=True", f.read())


# ---------------------------------------------------------------- 云端桥客户端（本地 mock 服务）

class BridgeTestBase(unittest.IsolatedAsyncioTestCase):
    reply_pieces = ["好的，", "马上帮你", "打开记事本。", "还有别的吗？"]
    action: Any = {"type": "open_app", "name": "记事本"}
    hb_interval = 15.0
    hb_timeout = 45.0

    async def asyncSetUp(self) -> None:
        self.token = secrets.token_urlsafe(24)  # 测试内随机生成，不落盘
        self.received: list[tuple[str, str]] = []

        async def handler(text: str, session_id: str):
            self.received.append((text, session_id))
            if text == "boom":
                raise RuntimeError("llm down")
            pieces = self.reply_pieces if not text.startswith("echo:") else [text[5:] + "。"]
            for p in pieces:
                await asyncio.sleep(0.02)
                yield Delta(p)
            yield Done(emotion="happy", action=self.action if not text.startswith("echo:") else None)

        self.server = BridgeServer(host="127.0.0.1", port=0, generate_reply=handler,
                                   auth_token=self.token, require_auth=True,
                                   heartbeat_interval=self.hb_interval, heartbeat_timeout=self.hb_timeout)
        await self.server.start()
        self.url = f"ws://127.0.0.1:{self.server.port}"

    async def asyncTearDown(self) -> None:
        await self.server.stop()

    def client(self, token: str | None = None, **kw: Any) -> vs.BridgeClient:
        return vs.BridgeClient(self.url, self.token if token is None else token, session_id="pet-test", **kw)


async def collect(client: vs.BridgeClient, text: str) -> list[dict[str, Any]]:
    out = []
    async with contextlib.aclosing(client.chat(text)) as stream:
        async for ev in stream:
            out.append(ev)
    return out


class TestBridgeClient(BridgeTestBase):
    async def test_stream_and_done(self) -> None:
        c = self.client()
        try:
            evs = await collect(c, "帮我开记事本")
        finally:
            await c.close()
        deltas = [e["text"] for e in evs if e["type"] == "delta"]
        self.assertEqual(deltas, self.reply_pieces)
        self.assertEqual(evs[-1], {"type": "done", "emotion": "happy",
                                   "action": {"type": "open_app", "name": "记事本"}})
        self.assertEqual(self.received, [("帮我开记事本", "pet-test")])

    async def test_bad_token_rejected(self) -> None:
        c = self.client(token="wrong-token")
        with self.assertRaises(vs.BridgeAuthError):
            await collect(c, "hi")
        await c.close()
        self.assertEqual(self.received, [])

    async def test_server_error(self) -> None:
        c = self.client()
        with self.assertRaises(vs.BridgeError) as cm:
            await collect(c, "boom")
        self.assertEqual(cm.exception.code, "reply_failed")
        # 同一连接还能继续用
        evs = await collect(c, "echo:再来")
        self.assertEqual(evs[0], {"type": "delta", "text": "再来。"})
        await c.close()

    async def test_abandon_midway_no_crosstalk(self) -> None:
        c = self.client()
        async with contextlib.aclosing(c.chat("帮我开记事本")) as stream:
            async for ev in stream:
                break  # 打断：只拿第一片就放弃
        evs = await collect(c, "echo:第二轮")
        self.assertEqual([e for e in evs if e["type"] == "delta"], [{"type": "delta", "text": "第二轮。"}])
        self.assertIsNone(evs[-1]["action"])
        await c.close()

    async def test_reconnect_after_server_restart(self) -> None:
        c = self.client()
        await collect(c, "echo:一")
        port = self.server.port
        await self.server.stop()
        with self.assertRaises((vs.BridgeError, OSError)):
            await collect(c, "echo:二")
        self.server._requested_port = port
        await self.server.start()
        evs = await collect(c, "echo:三")
        self.assertEqual(evs[0]["text"], "三。")
        await c.close()


class TestBridgeHeartbeat(BridgeTestBase):
    hb_interval = 0.1
    hb_timeout = 0.35

    async def test_client_answers_ping(self) -> None:
        c = self.client()
        await c.connect()
        await asyncio.sleep(1.0)  # 若不回 pong，服务器 0.35s 后会断开
        self.assertTrue(c.connected)
        self.assertEqual(self.server.manager.count, 1)
        evs = await collect(c, "echo:还在")
        self.assertEqual(evs[0]["text"], "还在。")
        await c.close()


# ---------------------------------------------------------------- TTS / ASR HTTP 适配器（本地 mock）

class TestHTTPAdapters(unittest.IsolatedAsyncioTestCase):
    async def test_gpt_sovits_v2(self) -> None:
        wav = vs.pcm_to_wav(tone(100), 32000)

        def h(method, path, headers, body):
            if path.startswith("/tts"):
                return 200, "audio/wav", wav
            if path.startswith("/set_"):
                return 200, "application/json", b'{"message":"success"}'
            return 404, "text/plain", b"no"

        with LocalHTTP(h) as srv:
            tts = vs.GPTSoVITSClient(base_url=srv.url, ref_audio_path=r"D:\ref\phoebe.wav",
                                     prompt_text="参考文本", gpt_weights=r"D:\w\Phoebe.ckpt",
                                     sovits_weights=r"D:\w\Phoebe.pth", params={"speed_factor": 1.1})
            data = await tts.synthesize_async("你好呀。")
            await asyncio.to_thread(tts.load_weights)
        self.assertEqual(data, wav)
        samples, sr = vs.decode_wav(data)
        self.assertEqual(sr, 32000)
        req = json.loads(srv.requests[0]["body"])
        self.assertEqual(req["text"], "你好呀。")
        self.assertEqual(req["ref_audio_path"], r"D:\ref\phoebe.wav")
        self.assertEqual(req["prompt_text"], "参考文本")
        self.assertEqual(req["media_type"], "wav")
        self.assertEqual(req["speed_factor"], 1.1)
        paths = [r["path"] for r in srv.requests[1:]]
        self.assertTrue(paths[0].startswith("/set_gpt_weights?weights_path="))
        self.assertTrue(paths[1].startswith("/set_sovits_weights?weights_path="))

    async def test_gpt_sovits_sanitizes_before_sending(self) -> None:
        wav = vs.pcm_to_wav(tone(80), 32000)

        def h(method, path, headers, body):
            req = json.loads(body.decode("utf-8"))
            # 模拟 Windows GPT-SoVITS 校验：任何 GBK 不可编码字符返回 400
            try:
                req["text"].encode("gbk")
            except UnicodeEncodeError as exc:
                return 400, "application/json", json.dumps({"message": "tts failed", "Exception": str(exc)}).encode()
            return 200, "audio/wav", wav

        with LocalHTTP(h) as srv:
            tts = vs.GPTSoVITSClient(base_url=srv.url)
            data = await tts.synthesize_async("名字这东西，你还真没告诉过我呀 (\u30fb_\u30fb; 😊")
        self.assertEqual(data, wav)
        sent_text = json.loads(srv.requests[0]["body"])["text"]
        self.assertNotIn("\u30fb", sent_text)
        self.assertIn("名字这东西", sent_text)

    async def test_gpt_sovits_error(self) -> None:
        with LocalHTTP(lambda *a: (400, "application/json", b'{"message":"bad"}')) as srv:
            tts = vs.GPTSoVITSClient(base_url=srv.url)
            with self.assertRaises(vs.TTSError):
                await tts.synthesize_async("x")

    async def test_openai_compatible_asr(self) -> None:
        def h(method, path, headers, body):
            return 200, "application/json", json.dumps({"text": " 打开记事本 "}).encode()

        with LocalHTTP(h) as srv:
            asr = vs.create_asr({"provider": "openai_compatible",
                                 "openai_compatible": {"base_url": srv.url + "/v1", "api_key": "test-key",
                                                       "model": "m1", "use_system_proxy": False}}, SR)
            s = asr.start_session()
            s.feed(tone(200))
            s.feed(tone(200))
            text = await s.finish()
        self.assertEqual(text, "打开记事本")
        r = srv.requests[0]
        self.assertEqual(r["path"], "/v1/audio/transcriptions")
        self.assertEqual(r["headers"]["Authorization"], "Bearer test-key")
        self.assertIn(b'name="model"\r\n\r\nm1', r["body"])
        self.assertIn(b'filename="speech.wav"', r["body"])
        self.assertIn(b"RIFF", r["body"])

    def test_asr_requires_key_and_known_provider(self) -> None:
        with self.assertRaises(vs.ConfigError):
            vs.create_asr({"provider": "openai_compatible",
                           "openai_compatible": {"api_key": "<ASR_API_KEY>", "api_key_env": "NO_SUCH_ENV_X1"}}, SR)
        with self.assertRaises(vs.ConfigError):
            vs.create_asr({"provider": "nope"}, SR)


# ---------------------------------------------------------------- 播放队列

class TestPlayer(unittest.TestCase):
    def test_queue_and_stop(self) -> None:
        be = FakeBackend()
        p = vs.AudioPlayer(be).start()
        try:
            for _ in range(2):
                p.enqueue(vs.pcm_to_wav(tone(50), SR))
            self.assertTrue(p.wait_idle(3))
            self.assertEqual(len(be.played), 2)
            p.enqueue(vs.pcm_to_wav(tone(2000), SR))
            p.enqueue(vs.pcm_to_wav(tone(2000), SR))
            time.sleep(0.15)
            self.assertTrue(p.is_playing)
            t0 = time.monotonic()
            p.stop()
            self.assertTrue(p.wait_idle(1))
            self.assertLess(time.monotonic() - t0, 0.3)
            self.assertEqual(be.interrupted, 1)
            self.assertEqual(len(be.played), 2)
        finally:
            p.close()


# ---------------------------------------------------------------- 端到端编排（mock ASR/TTS/扬声器 + 本地桥）

class FakeASR(vs.ASRAdapter):
    def __init__(self, text: str, delay: float = 0.0) -> None:
        super().__init__({}, SR)
        self.text, self.delay, self.bytes_fed = text, delay, 0

    def start_session(self) -> vs.ASRSession:
        outer = self

        async def t(pcm: bytes) -> str:
            outer.bytes_fed += len(pcm)
            await asyncio.sleep(outer.delay)
            return outer.text
        return vs.BufferedASRSession(t)


class TestPipeline(BridgeTestBase):
    reply_pieces = ["好的（点头），", "马上帮你打开记事本。", "还有", "别的吗？"]
    action = {"type": "open_app", "name": "记事本"}

    def make_service(self, tts: FakeTTS, asr_text: str = "帮我开记事本") -> tuple[vs.VoiceService, dict]:
        tmp = tempfile.mkdtemp()
        exe = os.path.join(tmp, "notepad.exe")
        with open(exe, "wb") as f:
            f.write(b"MZ")
        self.addCleanup(lambda: (os.remove(exe), os.rmdir(tmp)))
        rec: dict[str, Any] = {"popen": PopenRecorder(), "emotion": [], "sent": [], "actions": []}
        wl = AppWhitelist.from_config({"apps": {"记事本": exe}}, popen=rec["popen"])
        player = vs.AudioPlayer(FakeBackend()).start()
        self.addCleanup(player.close)
        svc = vs.VoiceService(
            asr=FakeASR(asr_text), bridge=self.client(), tts=tts, player=player, whitelist=wl,
            vad=make_vad(), splitter_cfg={"min_chars": 4}, min_utterance_ms=300,
            on_emotion=rec["emotion"].append, on_reply_sentence=rec["sent"].append,
            on_action_result=rec["actions"].append,
        )
        return svc, rec

    async def feed(self, svc: vs.VoiceService, pcm: bytes) -> None:
        step = svc.vad.frame_bytes
        for off in range(0, len(pcm), step):
            await svc.feed_audio(pcm[off:off + step])

    async def test_voice_to_reply_and_open_app(self) -> None:
        tts = FakeTTS()
        svc, rec = self.make_service(tts)
        try:
            await self.feed(svc, silence(400) + tone(900) + silence(900))
            await svc.wait_reply()
            await asyncio.to_thread(svc.player.wait_idle, 5)
        finally:
            await svc.bridge.close()
        self.assertEqual(self.received, [("帮我开记事本", "pet-test")])
        self.assertGreater(svc.asr.bytes_fed, SR * 2 * 0.9)
        self.assertEqual(tts.calls, ["好的，马上帮你打开记事本。", "还有别的吗？"])  # 括号动作被剔除
        self.assertEqual(rec["sent"], tts.calls)
        self.assertEqual(len(svc.player.backend.played), 2)
        self.assertEqual(rec["emotion"], ["happy"])
        self.assertEqual(len(rec["popen"].calls), 1)
        self.assertTrue(rec["actions"][0].ok)

    async def test_noise_click_does_not_trigger(self) -> None:
        svc, rec = self.make_service(FakeTTS())
        await self.feed(svc, silence(300) + tone(240) + silence(900))  # 触发 start 但有效时长 < 300ms
        await svc.wait_reply()
        await svc.bridge.close()
        self.assertEqual(self.received, [])

    async def test_barge_in_stops_playback_and_reply(self) -> None:
        tts = FakeTTS(delay=0.05, audio_ms=1500)
        svc, rec = self.make_service(tts)
        try:
            await self.feed(svc, silence(300) + tone(900) + silence(700))
            # 等第一句开始播放
            for _ in range(200):
                if svc.player.is_playing:
                    break
                await asyncio.sleep(0.01)
            self.assertTrue(svc.player.is_playing)
            calls_before = len(tts.calls)
            # 用户插话（音量足以越过 boost 后的门限）
            await self.feed(svc, tone(300, amp=12000))
            self.assertEqual(svc.barge_in_count, 1)
            self.assertTrue(await asyncio.to_thread(svc.player.wait_idle, 0.5))
            self.assertGreaterEqual(svc.player.backend.interrupted, 1)
            await asyncio.sleep(0.3)
            self.assertLessEqual(len(tts.calls), calls_before + 1)
            self.assertFalse(svc.player.is_playing)
        finally:
            await svc.bridge.close()

    async def test_text_mode_reply(self) -> None:
        tts = FakeTTS()
        svc, rec = self.make_service(tts)
        done = await svc.reply("echo:你好呀，今天过得怎么样")
        await svc.bridge.close()
        self.assertEqual(done["emotion"], "happy")
        self.assertEqual(tts.calls, ["你好呀，今天过得怎么样。"])
        self.assertEqual(rec["popen"].calls, [])

    async def test_calm_meta_triggers_local_emotion_fallback_and_sanitizes_tts(self) -> None:
        # 独立 mock 桥：META 固定 calm，文本带害羞语气和 GBK 不可编码颜文字
        async def calm_kaomoji_handler(text: str, session_id: str):
            self.received.append((text, session_id))
            yield Delta("别这样夸我啦，怪不好意思的 (\u30fb_\u30fb;)")
            yield Done(emotion="calm", action=None)

        srv = BridgeServer(
            host="127.0.0.1", port=0, generate_reply=calm_kaomoji_handler,
            auth_token=self.token, require_auth=True,
        )
        await srv.start()
        self.addAsyncCleanup(srv.stop)

        tts = FakeTTS()
        svc, rec = self.make_service(tts)
        svc.bridge = vs.BridgeClient(f"ws://127.0.0.1:{srv.port}", self.token, session_id="pet-test")
        with self.assertLogs("voice", level="INFO") as cm:
            done = await svc.reply("你真可爱")
            await asyncio.to_thread(svc.player.wait_idle, 3)
        await svc.bridge.close()

        self.assertEqual(done["emotion"], "shy")
        self.assertEqual(rec["emotion"], ["shy"])
        self.assertEqual(len(tts.calls), 1)
        tts.calls[0].encode("gbk")
        self.assertNotIn("\u30fb", tts.calls[0])
        self.assertIn("怪不好意思的", tts.calls[0])
        # 验证诊断日志包含稳定 session_id 且不泄露 token
        joined_logs = "\n".join(cm.output)
        self.assertIn("session_id=pet-test", joined_logs)
        self.assertNotIn(self.token, joined_logs)

    async def test_mic_pause_stops_processing_and_resumes_cleanly(self) -> None:
        tts = FakeTTS()
        svc, _rec = self.make_service(tts)
        events: list[bool] = []
        svc.on_mic_paused = events.append
        try:
            self.assertFalse(svc.mic_paused)
            self.assertTrue(svc.set_mic_paused(True))
            self.assertTrue(svc.mic_paused)

            # 暂停期间喂入完整语音，不应调用 ASR 或 bridge
            await self.feed(svc, silence(400) + tone(900) + silence(900))
            await svc.wait_reply()
            self.assertEqual(svc.asr.bytes_fed, 0)
            self.assertEqual(self.received, [])

            # 恢复后正常检测、识别、回复
            self.assertFalse(svc.set_mic_paused(False))
            await self.feed(svc, silence(300) + tone(900) + silence(900))
            await svc.wait_reply()
            await asyncio.to_thread(svc.player.wait_idle, 5)
            self.assertGreater(svc.asr.bytes_fed, 0)
            self.assertEqual(self.received, [("帮我开记事本", "pet-test")])
            self.assertEqual(events, [True, False])

            # 说话中途暂停应放弃未结束的 ASR 会话并回到 idle
            await self.feed(svc, silence(200) + tone(300))
            self.assertEqual(svc._state, "listening")
            svc.set_mic_paused(True)
            self.assertIsNone(svc._asr_session)
            self.assertEqual(svc._state, "idle")
        finally:
            await svc.bridge.close()


# ---------------------------------------------------------------- 配置 / 无密钥检查

class TestConfig(unittest.TestCase):
    def test_example_config_loads_and_has_only_placeholders(self) -> None:
        path = os.path.join(HERE, "config.example.json")
        cfg = vs.load_config(path)
        self.assertTrue(vs.is_placeholder(cfg["bridge"]["token"]))
        self.assertTrue(vs.is_placeholder(cfg["asr"]["openai_compatible"]["api_key"]))
        self.assertTrue(vs.is_placeholder(cfg["asr"]["dashscope"]["api_key"]))
        self.assertEqual(cfg["tts"]["base_url"], "http://127.0.0.1:9880")
        self.assertEqual(cfg["vad"]["min_rms"], 300)

    def test_placeholder_token_refused(self) -> None:
        cfg = vs.load_config(os.path.join(HERE, "config.example.json"))
        cfg["bridge"]["token_env"] = "NO_SUCH_ENV_X2"
        with self.assertRaises(vs.ConfigError):
            vs.build_bridge(cfg)
        cfg["bridge"]["token"] = "abc"
        with self.assertRaises(vs.ConfigError):  # url 仍是占位符
            vs.build_bridge(cfg)
        cfg["bridge"]["url"] = "ws://127.0.0.1:18765"
        self.assertIsInstance(vs.build_bridge(cfg), vs.BridgeClient)
        self.assertNotIn("abc", repr(vs.build_bridge(cfg)))

    def test_no_secrets_in_pkg2_files(self) -> None:
        pat = re.compile(r"(sk-[A-Za-z0-9]{16,}|Bearer\s+[A-Za-z0-9_\-]{24,}|\"(token|api_key)\"\s*:\s*\"[A-Za-z0-9_\-]{16,}\")")
        for name in ("voice_service.py", "whitelist.py", "config.example.json", "README-PKG2.md"):
            p = os.path.join(HERE, name)
            if not os.path.exists(p):
                continue
            with open(p, encoding="utf-8") as f:
                self.assertIsNone(pat.search(f.read()), name)


class TestLatencyAndSpeedOptimizations(unittest.IsolatedAsyncioTestCase):
    def test_short_command_adaptive_vad_endpoint(self) -> None:
        vad = vs.EnergyVAD(
            sample_rate=SR,
            frame_ms=FRAME_MS,
            start_ms=120,
            end_silence_ms=600,
            short_end_silence_ms=360,
            short_utterance_max_ms=2200,
        )
        # 短指令（~700ms 语音）只需 ~360ms 静音即判停（无需干等 600ms）
        pcm_short = silence(200) + tone(700) + silence(450)
        events = []
        for off in range(0, len(pcm_short), vad.frame_bytes):
            events.extend(vad.process(pcm_short[off:off + vad.frame_bytes]))
        ends = [e for e in events if e.kind == "end"]
        self.assertEqual(len(ends), 1)
        self.assertLessEqual(ends[0].silence_tail_ms, 420.0)

        # 长句（~2600ms 语音）超过 short_utterance_max_ms，需要完整 600ms 静音才判停
        vad2 = vs.EnergyVAD(
            sample_rate=SR,
            frame_ms=FRAME_MS,
            start_ms=120,
            end_silence_ms=600,
            short_end_silence_ms=360,
            short_utterance_max_ms=2200,
        )
        pcm_long_mid_pause = silence(200) + tone(2600) + silence(450) + tone(400) + silence(700)
        ends2 = []
        for off in range(0, len(pcm_long_mid_pause), vad2.frame_bytes):
            for ev in vad2.process(pcm_long_mid_pause[off:off + vad2.frame_bytes]):
                if ev.kind == "end":
                    ends2.append(ev)
        self.assertEqual(len(ends2), 1, "long utterance must keep 600ms silence tolerance")
        self.assertGreaterEqual(ends2[0].silence_tail_ms, 570.0)

    def test_cue_beep_and_audio_cache(self) -> None:
        w1 = vs.synthesize_cue_beep("ok", SR)
        w2 = vs.synthesize_cue_beep("ok", SR)
        self.assertTrue(w1.startswith(b"RIFF"))
        self.assertIs(w1, w2)
        samples, sr = vs.decode_wav(w1)
        self.assertEqual(sr, SR)
        self.assertGreater(len(samples), 100)

        cache = vs.CueAudioCache(max_entries=2)
        self.assertIsNone(cache.get("a"))
        cache.put("a", b"wav-a")
        cache.put("b", b"wav-b")
        self.assertEqual(cache.get("a"), b"wav-a")
        cache.put("c", b"wav-c")  # 淘汰最久未用的 b
        self.assertIsNone(cache.get("b"))
        self.assertEqual(cache.get("c"), b"wav-c")

    async def test_speak_brief_uses_cue_cache_and_beep_skips_tts(self) -> None:
        tts = FakeTTS(delay=0.05)
        player = vs.AudioPlayer(FakeBackend()).start()
        try:
            wl = AppWhitelist.from_config({"apps": {"记事本": r"C:\Windows\System32\notepad.exe"}}, check_exists=False)
            svc = vs.VoiceService(
                asr=vs.MockASR({}, SR),
                bridge=vs.BridgeClient("ws://127.0.0.1:1", "tok"),
                mode="local",
                tts=tts,
                player=player,
                whitelist=wl,
                vad=make_vad(),
                fast_path_cue_mode="beep",
                cache_cue_audio=True,
            )
            # 1. speak_brief 首次调用 TTS，第二次命中缓存不再调用 TTS
            hit1 = await svc.speak_brief("好哒，收到啦。")
            hit2 = await svc.speak_brief("好哒，收到啦。")
            self.assertFalse(hit1)
            self.assertTrue(hit2)
            self.assertEqual(len(tts.calls), 1)

            # 2. 本地快路径 cue_mode="beep" 执行 pause_voice 不调 GPT-SoVITS 且记录 latency_profile
            with self.assertLogs("voice", level="INFO") as cm:
                res = await svc.reply("暂停监听")
            self.assertIsNotNone(res)
            self.assertTrue(res["local_handled"])
            self.assertEqual(len(tts.calls), 1, "beep mode must skip GPT-SoVITS for local command")
            self.assertIsNotNone(svc.last_latency)
            self.assertEqual(svc.last_latency["path"], "local_fastpath")
            self.assertEqual(svc.last_latency["cue_mode"], "beep")
            self.assertLess(svc.last_latency["reaction_ms"], 50.0)
            self.assertTrue(any("latency_profile" in line for line in cm.output))
        finally:
            player.close()

    async def test_openai_asr_keep_alive_reuse_and_prewarm(self) -> None:
        calls = 0

        def handler(method: str, path: str, headers: Any, body: bytes):
            nonlocal calls
            calls += 1
            return 200, "application/json", json.dumps({"text": f"识别{calls}"}).encode("utf-8")

        with LocalHTTP(handler) as srv:
            asr = vs.OpenAICompatibleASR(
                {"base_url": srv.url, "api_key": "k", "use_system_proxy": False, "keep_alive": True},
                SR,
            )
            asr.prewarm()
            t1 = await asr.transcribe(tone(120))
            t2 = await asr.transcribe(tone(120))
            asr._close_conn()
        self.assertEqual((t1, t2), ("识别1", "识别2"))


class TestLocalOnlyMode(unittest.IsolatedAsyncioTestCase):
    def test_default_configs_are_local_mode(self) -> None:
        self.assertEqual(vs.DEFAULT_CONFIG["mode"], "local")
        self.assertFalse(vs.DEFAULT_CONFIG["bridge"]["enabled"])
        for fname in ("config.example.json", "config.json"):
            p = os.path.join(HERE, fname)
            if os.path.isfile(p):
                cfg = vs.load_config(p)
                self.assertEqual(vs.resolve_service_mode(cfg), "local", fname)
                self.assertFalse(cfg["bridge"]["enabled"], fname)

    def test_local_mode_build_service_skips_bridge_even_with_placeholders(self) -> None:
        cfg = vs.load_config(os.path.join(HERE, "config.example.json"))
        cfg["mode"] = "local"
        cfg["bridge"]["enabled"] = False
        cfg["bridge"]["token_env"] = "NO_SUCH_ENV_LOCAL"
        svc = vs.build_service(cfg, with_asr=False, backend=FakeBackend())
        try:
            self.assertTrue(svc.is_local_mode)
            self.assertEqual(svc.mode, "local")
            self.assertIsNone(svc.bridge)
            self.assertIsNotNone(svc.skill_dispatcher)
            self.assertGreaterEqual(svc.skill_dispatcher.registry.count, 7)
        finally:
            svc.player.close()

    async def test_local_mode_commands_beep_and_bubble_no_tts_no_cloud(self) -> None:
        from skill_runtime import SkillDispatcher, SkillRegistry

        class ForbiddenBridge:
            async def connect(self) -> None:
                raise AssertionError("local mode must never call bridge.connect()")

            def chat(self, text: str):
                raise AssertionError(f"local mode must never call bridge.chat({text!r})")

        tts = FakeTTS(delay=0.01)
        backend = FakeBackend()
        player = vs.AudioPlayer(backend).start()
        try:
            wl = AppWhitelist.from_config(
                {"apps": {"记事本": r"C:\Windows\System32\notepad.exe"}},
                check_exists=False,
            )
            reg = SkillRegistry.from_directory(os.path.join(HERE, "skills"))
            motions: list[tuple[Any, Any]] = []
            keys_sent: list[tuple[int, int]] = []
            dispatcher = SkillDispatcher(
                reg,
                whitelist=wl,
                trigger_motion=lambda clip_id=None, state=None: motions.append((clip_id, state)),
                key_sender=lambda vk, steps=1: keys_sent.append((vk, steps)) or True,
            )
            skill_results: list[Any] = []
            bubbles: list[tuple[str, str, bool]] = []
            svc = vs.VoiceService(
                asr=vs.MockASR({}, SR),
                bridge=ForbiddenBridge(),  # type: ignore[arg-type]
                mode="local",
                tts=tts,
                player=player,
                whitelist=wl,
                vad=make_vad(),
                skill_dispatcher=dispatcher,
                on_skill_result=skill_results.append,
                on_bubble=lambda text, kind, is_err: bubbles.append((text, kind, is_err)),
                fast_path_enabled=True,
                fast_path_cue_mode="beep",
            )

            # 1. 查时间（本地命令：beep + bubble，不走 TTS，不连云端）
            r_time = await svc.reply("现在几点了")
            self.assertIsNotNone(r_time)
            self.assertTrue(r_time["local_handled"])
            self.assertEqual(r_time["skill_id"], "tell_time")
            self.assertTrue(r_time["ok"])
            self.assertEqual(len(tts.calls), 0, "beep mode commands must not invoke Phoebe TTS")
            self.assertEqual(svc.last_latency["path"], "local_fastpath")
            self.assertEqual(svc.last_latency["cue_mode"], "beep")

            # 2. 调音量
            r_vol = await svc.reply("音量调大一点")
            self.assertIsNotNone(r_vol)
            self.assertEqual(r_vol["skill_id"], "media_control")
            self.assertTrue(r_vol["ok"])
            self.assertGreaterEqual(len(keys_sent), 1)
            self.assertEqual(len(tts.calls), 0)

            # 3. 桌宠动作
            r_motion = await svc.reply("伸个懒腰")
            self.assertIsNotNone(r_motion)
            self.assertEqual(r_motion["skill_id"], "play_motion")
            self.assertTrue(r_motion["ok"])
            self.assertTrue(any(c == "idle_stretch_01" for c, _ in motions))
            self.assertEqual(len(tts.calls), 0)

            # 4. 暂停监听 -> 产生气泡 + beep
            r_pause = await svc.reply("暂停监听")
            self.assertIsNotNone(r_pause)
            self.assertTrue(svc.mic_paused)
            self.assertTrue(any("暂停" in b[0] for b in bubbles))
            self.assertEqual(len(tts.calls), 0)

            # 确认至少收集了 3 条诚实的 skill_result
            self.assertEqual([r.skill_id for r in skill_results], ["tell_time", "media_control", "play_motion"])
        finally:
            player.close()

    async def test_local_mode_chat_fallback_uses_phoebe_tts_and_honest_cloud_hint(self) -> None:
        class ForbiddenBridge:
            async def connect(self) -> None:
                raise AssertionError("local mode must never call bridge.connect()")

            def chat(self, text: str):
                raise AssertionError(f"local mode must never call bridge.chat({text!r})")

        tts = FakeTTS(delay=0.01)
        player = vs.AudioPlayer(FakeBackend()).start()
        try:
            wl = AppWhitelist.from_config({"apps": {}}, check_exists=False)
            bubbles: list[tuple[str, str, bool]] = []
            emotions: list[str] = []
            svc = vs.VoiceService(
                asr=vs.MockASR({}, SR),
                bridge=ForbiddenBridge(),  # type: ignore[arg-type]
                mode="local",
                tts=tts,
                player=player,
                whitelist=wl,
                vad=make_vad(),
                on_emotion=emotions.append,
                on_bubble=lambda text, kind, is_err: bubbles.append((text, kind, is_err)),
                fast_path_enabled=True,
                fast_path_cue_mode="beep",
                cache_cue_audio=True,
            )

            # 1. 问候语 -> 短句人设回复 + Phoebe TTS + 气泡
            r1 = await svc.reply("你好呀")
            self.assertIsNotNone(r1)
            self.assertTrue(r1["local_chat"])
            self.assertIn("小鱼儿", r1["reply"])
            self.assertEqual(len(tts.calls), 1)
            self.assertEqual(svc.last_latency["path"], "local_chat")
            self.assertEqual(svc.last_latency["cue_mode"], "tts")

            # 2. 未在白名单中的应用 -> 命令错误：仅 beep + 气泡，绝不等待 TTS
            r2 = await svc.reply("打开原神")
            self.assertIsNotNone(r2)
            self.assertTrue(r2["local_chat"])
            self.assertTrue(r2["is_error"])
            self.assertIn("白名单", r2["reply"])
            self.assertEqual(len(tts.calls), 1, "command error must use beep+bubble without TTS wait")
            self.assertEqual(svc.last_latency["cue_mode"], "beep")
            self.assertTrue(any("原神" in b[0] and b[2] is True for b in bubbles))

            # 3. 深度聊天 -> 诚实告知需要云端模式
            with self.assertLogs("voice", level="INFO") as cm:
                r3 = await svc.reply("请帮我深入分析一下量子纠缠的原理")
            self.assertIsNotNone(r3)
            self.assertTrue(r3["local_chat"])
            self.assertFalse(r3["is_error"])
            self.assertIn("云端模式", r3["reply"])
            self.assertEqual(len(tts.calls), 2)
            self.assertTrue(any("latency_profile" in line and "path=local_chat" in line for line in cm.output))

            # 4. 重复同样深度聊天 -> 命中缓存不再重复调 TTS
            r4 = await svc.reply("再讲讲相对论吧")
            self.assertIsNotNone(r4)
            self.assertEqual(len(tts.calls), 2, "identical fallback reply should hit CueAudioCache")
            self.assertTrue(svc.last_latency["cue_cached"])
            self.assertGreaterEqual(len(bubbles), 4)
            self.assertGreaterEqual(len(emotions), 4)
        finally:
            player.close()


class TestRealDeviceLogFixes(unittest.IsolatedAsyncioTestCase):
    def test_router_log_utterances_suffixes_aliases_and_longest_match(self) -> None:
        from local_router import LocalFastPathRouter

        wl = AppWhitelist.from_config(
            {
                "apps": {
                    "记事本": r"C:\Windows\System32\notepad.exe",
                    "计算器": r"C:\Windows\System32\calc.exe",
                    "豆包": {"path": r"D:\DaMoXin\Doubao\Doubao.exe"},
                    "UU加速器": r"C:\Program Files\Netease\UU\uu.exe",
                    "QQ": r"C:\Program Files\Tencent\QQ\QQ.exe",
                    "QQ音乐": r"C:\Program Files\Tencent\QQMusic\QQMusic.exe",
                },
                "cooldown_sec": 0.0,
            },
            check_exists=False,
        )
        router = LocalFastPathRouter(wl)

        # 真机日志精确语句与后缀/填充词/别名/拼音匹配
        open_cases = (
            ("打开豆包这个软件。", "豆包"),
            ("打开豆包这个软件", "豆包"),
            ("帮我打开豆包软件", "豆包"),
            ("打开豆包应用", "豆包"),
            ("打开豆包程序", "豆包"),
            ("小鱼小鱼小鱼，打开灯播。", "豆包"),
            ("打开豆光。", "豆包"),
            ("我说的是打开豆包。", "豆包"),
            ("打开UU加速器。", "UU加速器"),
            ("打开悠悠加速器", "UU加速器"),
            ("帮我打开悠悠加速器这个软件", "UU加速器"),
            ("打开优优加速器应用", "UU加速器"),
            ("打开网易UU加速器", "UU加速器"),
            # 最长匹配优先：QQ音乐 胜过 QQ
            ("打开QQ音乐这个软件", "QQ音乐"),
            ("打开QQ这个软件", "QQ"),
        )
        for utt, expected_app in open_cases:
            m = router.route(utt)
            self.assertIsNotNone(m, f"expected open_app route for {utt!r}")
            self.assertEqual(m.intent, "open_app", utt)
            self.assertEqual(m.args.get("name"), expected_app, utt)

        close_cases = (
            ("小鱼小鱼关闭导博。", "豆包"),
            ("关闭豆包这个软件后台", "豆包"),
            ("关闭悠悠加速器后台", "UU加速器"),
            ("把UU加速器这个程序关掉", "UU加速器"),
        )
        for utt, expected_app in close_cases:
            m = router.route(utt)
            self.assertIsNotNone(m, f"expected close_app route for {utt!r}")
            self.assertEqual(m.intent, "close_app", utt)
            self.assertEqual(m.args.get("name"), expected_app, utt)

        # 安全边界：否定句与非白名单应用不命中快路径
        self.assertIsNone(router.route("不要打开豆包这个软件"))
        self.assertIsNone(router.route("打开原神这个软件"))

    async def test_whitelist_hot_reload_on_config_change_without_restart(self) -> None:
        from skill_runtime import SkillDispatcher, SkillRegistry

        with tempfile.TemporaryDirectory() as tmpdir:
            uu_exe = os.path.join(tmpdir, "uu.exe")
            doubao_exe = os.path.join(tmpdir, "Doubao.exe")
            for p in (uu_exe, doubao_exe):
                with open(p, "wb") as f:
                    f.write(b"MZ")

            cfg_path = os.path.join(tmpdir, "config.json")
            initial_cfg = {
                "mode": "local",
                "whitelist": {
                    "cooldown_sec": 0.0,
                    "apps": {
                        "豆包": doubao_exe,
                    },
                    "aliases": {},
                },
            }
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(initial_cfg, f, ensure_ascii=False)

            popen = PopenRecorder()
            wl = AppWhitelist.from_config(initial_cfg["whitelist"], popen=popen, check_exists=True)
            reg = SkillRegistry.from_directory(os.path.join(HERE, "skills"))
            disp = SkillDispatcher(reg, whitelist=wl, auto_approve_local_whitelist=True)
            tts = FakeTTS(delay=0.05)
            player = vs.AudioPlayer(FakeBackend()).start()
            bubbles: list[tuple[str, str, bool]] = []
            svc = vs.VoiceService(
                asr=vs.MockASR({}, SR),
                bridge=None,
                mode="local",
                tts=tts,
                player=player,
                whitelist=wl,
                vad=make_vad(),
                skill_dispatcher=disp,
                on_bubble=lambda text, kind, is_err: bubbles.append((text, kind, is_err)),
                fast_path_enabled=True,
                fast_path_cue_mode="beep",
                config_path=cfg_path,
            )
            try:
                # 1. 保存前：UU加速器不在白名单，命令错误走 beep+bubble，绝不调用 TTS
                r_before = await svc.reply("打开UU加速器。")
                self.assertIsNotNone(r_before)
                self.assertTrue(r_before["is_error"])
                self.assertEqual(len(tts.calls), 0)
                self.assertEqual(len(popen.calls), 0)

                # 2. 模拟设置页将 UU加速器 写入同一 config.json（无需重启 VoiceService）
                updated_cfg = {
                    "mode": "local",
                    "whitelist": {
                        "cooldown_sec": 0.0,
                        "apps": {
                            "豆包": doubao_exe,
                            "UU加速器": uu_exe,
                        },
                        "aliases": {},
                    },
                }
                with open(cfg_path, "w", encoding="utf-8") as f:
                    json.dump(updated_cfg, f, ensure_ascii=False)
                # 确保 mtime_ns 变化（避免同一毫秒内文件系统时间戳精度相同）
                st = os.stat(cfg_path)
                os.utime(cfg_path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))

                # 3. 不重启服务，直接发语音语句 -> 触发热重载日志并命中 UU加速器
                with self.assertLogs("voice", level="INFO") as cm:
                    r_after = await svc.reply("打开悠悠加速器这个软件")
                self.assertIsNotNone(r_after)
                self.assertTrue(r_after["local_handled"])
                self.assertEqual(r_after["skill_id"], "open_app")
                self.assertTrue(r_after["ok"])
                self.assertEqual(len(popen.calls), 1)
                self.assertEqual(popen.calls[0][0], [uu_exe])
                self.assertEqual(len(tts.calls), 0)
                self.assertTrue(
                    any("whitelist hot-reloaded" in line and "UU加速器" in line for line in cm.output),
                    cm.output,
                )
            finally:
                player.close()

    async def test_asr_direct_defaults_and_fast_timeout_fallback(self) -> None:
        # 1. 默认直连（use_system_proxy=False）与 8s 超时，避免误走系统代理或 20s 死等
        asr = vs.OpenAICompatibleASR({"api_key": "k"}, SR)
        self.assertFalse(asr.use_proxy)
        self.assertEqual(asr.timeout, 8.0)

        # 2. ASR 超时时快速 beep + 气泡兜底，绝不静默等待或调用 TTS
        class SlowTimeoutASR(vs.ASRAdapter):
            timeout = 0.08

            def start_session(self) -> vs.ASRSession:
                async def _slow(_pcm: bytes) -> str:
                    await asyncio.sleep(2.0)
                    return "never"
                return vs.BufferedASRSession(_slow)

        tts = FakeTTS(delay=0.1)
        player = vs.AudioPlayer(FakeBackend()).start()
        bubbles: list[tuple[str, str, bool]] = []
        states: list[str] = []
        svc = vs.VoiceService(
            asr=SlowTimeoutASR({}, SR),
            bridge=None,
            mode="local",
            tts=tts,
            player=player,
            whitelist=AppWhitelist.from_config({"apps": {}}, check_exists=False),
            vad=make_vad(),
            on_bubble=lambda text, kind, is_err: bubbles.append((text, kind, is_err)),
            on_state=states.append,
            asr_timeout_sec=0.08,
        )
        try:
            sess = svc.asr.start_session()
            sess.feed(tone(200))
            t0 = time.perf_counter()
            await svc._handle_utterance(sess, svc._gen)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.assertLess(elapsed_ms, 500.0)
            self.assertEqual(len(tts.calls), 0, "ASR timeout fallback must not call TTS")
            self.assertIsNotNone(svc.last_latency)
            self.assertEqual(svc.last_latency["path"], "asr_timeout")
            self.assertEqual(svc.last_latency["cue_mode"], "beep")
            self.assertTrue(any("超时" in b[0] and b[2] is True for b in bubbles), bubbles)
        finally:
            player.close()

    async def test_local_command_error_strips_suffix_and_uses_beep_bubble_only(self) -> None:
        tts = FakeTTS(delay=0.2)
        player = vs.AudioPlayer(FakeBackend()).start()
        bubbles: list[tuple[str, str, bool]] = []
        svc = vs.VoiceService(
            asr=vs.MockASR({}, SR),
            bridge=None,
            mode="local",
            tts=tts,
            player=player,
            whitelist=AppWhitelist.from_config({"apps": {}}, check_exists=False),
            vad=make_vad(),
            on_bubble=lambda text, kind, is_err: bubbles.append((text, kind, is_err)),
        )
        try:
            t0 = time.perf_counter()
            res = await svc.reply("打开未知软件这个软件")
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.assertIsNotNone(res)
            self.assertTrue(res["is_error"])
            self.assertIn("「未知」", res["reply"])
            self.assertNotIn("这个", res["reply"])
            self.assertEqual(len(tts.calls), 0)
            self.assertLess(elapsed_ms, 100.0)
            self.assertTrue(any(b[2] is True for b in bubbles))
        finally:
            player.close()


class TestHybridRoutingAndStopSpeech(unittest.IsolatedAsyncioTestCase):
    async def test_cloud_hybrid_routing_executes_locally_sends_event_to_cloud_and_no_double_exec(self) -> None:
        from skill_runtime import SkillDispatcher, SkillRegistry

        cloud_received: list[str] = []
        popen = PopenRecorder()
        wl = AppWhitelist.from_config(
            {"apps": {"记事本": r"C:\Windows\System32\notepad.exe"}, "cooldown_sec": 0.0},
            popen=popen,
            check_exists=False,
        )
        reg = SkillRegistry.from_directory(os.path.join(HERE, "skills"))
        disp = SkillDispatcher(
            reg,
            whitelist=wl,
            auto_approve_open_apps=["记事本"],
        )

        class HybridMockBridge:
            async def chat(self, text: str):
                cloud_received.append(text)
                yield {"type": "delta", "text": "好呀，已经帮你把记事本打开啦！"}
                # 模拟云端 META 误带了重复的 action 与 skill，必须被混合路由抑制
                yield {
                    "type": "done",
                    "emotion": "happy",
                    "action": {"type": "open_app", "name": "记事本"},
                    "skill": {"skill_id": "open_app", "args": {"name": "记事本"}},
                }

        tts = FakeTTS(audio_ms=40)
        player = vs.AudioPlayer(FakeBackend()).start()
        svc = vs.VoiceService(
            asr=vs.MockASR({}, SR),
            bridge=HybridMockBridge(),  # type: ignore[arg-type]
            mode="cloud",
            tts=tts,
            player=player,
            whitelist=wl,
            vad=make_vad(),
            skill_dispatcher=disp,
            fast_path_enabled=True,
            fast_path_cue_mode="beep",
        )
        try:
            res = await svc.reply("打开记事本")
            self.assertIsNotNone(res)
            self.assertTrue(res["local_handled"])
            self.assertTrue(res["hybrid_cloud"])
            self.assertTrue(res["cloud_replied"])
            self.assertTrue(res["ok"])
            self.assertIsNone(res["action"])
            # 关键断言：本地仅执行 1 次，绝不因云端 META 的 action/skill 重复执行
            self.assertEqual(len(popen.calls), 1)
            # 云端收到了包含本地事件+成功结果的上下文
            self.assertEqual(len(cloud_received), 1)
            self.assertIn("open_app(记事本)", cloud_received[0])
            self.assertIn("结果=成功", cloud_received[0])
            self.assertIn("打开记事本", cloud_received[0])
            # 小鱼儿以角色口吻语音回复
            self.assertTrue(any("已经帮你把记事本打开啦" in s for s in tts.calls))
        finally:
            player.close()

    async def test_cloud_hybrid_routing_honest_failure_and_bridge_fallback(self) -> None:
        from skill_runtime import SkillDispatcher, SkillRegistry

        cloud_received: list[str] = []
        wl = AppWhitelist.from_config(
            {"apps": {"记事本": r"C:\Windows\System32\notepad.exe"}, "cooldown_sec": 0.0},
            check_exists=False,
        )
        reg = SkillRegistry.from_directory(os.path.join(HERE, "skills"))

        async def deny_confirm(_req: dict[str, Any]) -> tuple[bool, str, bool]:
            return (False, "denied_by_user", False)

        disp = SkillDispatcher(reg, whitelist=wl, confirm_callback=deny_confirm)

        class HonestFailureBridge:
            async def chat(self, text: str):
                cloud_received.append(text)
                yield {"type": "delta", "text": "好的，既然你取消了，我就不关闭记事本啦。"}
                yield {"type": "done", "emotion": "calm", "action": None}

        tts = FakeTTS(audio_ms=30)
        player = vs.AudioPlayer(FakeBackend()).start()
        svc = vs.VoiceService(
            asr=vs.MockASR({}, SR),
            bridge=HonestFailureBridge(),  # type: ignore[arg-type]
            mode="cloud",
            tts=tts,
            player=player,
            whitelist=wl,
            vad=make_vad(),
            skill_dispatcher=disp,
            fast_path_enabled=True,
        )
        try:
            res = await svc.reply("关闭记事本")
            self.assertIsNotNone(res)
            self.assertFalse(res["ok"])
            self.assertEqual(res["status"], "denied_by_user")
            self.assertEqual(len(cloud_received), 1)
            self.assertIn("结果=未完成/失败", cloud_received[0])
            self.assertIn("denied_by_user", cloud_received[0])
            self.assertIn("绝不能谎称成功", cloud_received[0])

            # 当云端桥断开时，本地诚实兜底气泡与语音提示
            class BrokenBridge:
                async def chat(self, _text: str):
                    raise vs.BridgeError("closed", "network down")
                    yield  # pragma: no cover

            bubbles: list[tuple[str, str, bool]] = []
            svc.bridge = BrokenBridge()  # type: ignore[arg-type]
            svc.on_bubble = lambda t, k, e: bubbles.append((t, k, e))
            tts_before = len(tts.calls)
            res2 = await svc.reply("关闭记事本")
            if svc._cue_tasks:
                await asyncio.gather(*list(svc._cue_tasks), return_exceptions=True)
            self.assertIsNotNone(res2)
            self.assertFalse(res2["ok"])
            self.assertFalse(res2["cloud_replied"])
            self.assertTrue(any(e is True for _, _, e in bubbles))
            self.assertGreater(len(tts.calls), tts_before)
        finally:
            player.close()

    async def test_stop_speech_voice_command_and_ui_interrupt_clears_queue_and_resumes_mic(self) -> None:
        from local_router import is_stop_speech_utterance

        for phrase in ("闭嘴", "停", "别说了", "小鱼儿，别说了！", "停下", "不要说了", "安静点"):
            self.assertTrue(is_stop_speech_utterance(phrase), phrase)
        for non_stop in ("今天天气不错", "打开微信", "帮我停一下音乐吧为什么"):
            self.assertFalse(is_stop_speech_utterance(non_stop), non_stop)

        cloud_calls = 0

        class SlowBridge:
            async def chat(self, _text: str):
                nonlocal cloud_calls
                cloud_calls += 1
                yield {"type": "delta", "text": "第一句非常长的话正在播报中。"}
                await asyncio.sleep(0.4)
                yield {"type": "delta", "text": "第二句不该被播报。"}
                yield {"type": "done", "emotion": "calm", "action": None}

        backend = FakeBackend(chunk_delay=0.04)
        player = vs.AudioPlayer(backend).start()
        tts = FakeTTS(audio_ms=400)
        wl = AppWhitelist.from_config({"apps": {}})
        svc = vs.VoiceService(
            asr=FakeASR("闭嘴"),
            bridge=SlowBridge(),  # type: ignore[arg-type]
            mode="cloud",
            tts=tts,
            player=player,
            whitelist=wl,
            vad=make_vad(),
        )
        try:
            # 1. 启动一个长回复并让播放器进入播放态
            reply_task = asyncio.create_task(svc.reply("给我讲个长故事"))
            await asyncio.sleep(0.12)
            self.assertTrue(player.is_playing)

            # 2. 暂停麦克风后通过 UI stop_speech 打断 -> 播放立刻停止、TTS 队列清空、麦克风恢复
            svc.set_mic_paused(True)
            self.assertTrue(svc.mic_paused)
            stop_res = await svc.stop_speech(source="ui")
            await asyncio.gather(reply_task, return_exceptions=True)
            await asyncio.sleep(0.06)
            self.assertEqual(stop_res["intent"], "stop_speech")
            self.assertFalse(player.is_playing)
            self.assertFalse(svc.mic_paused, "stop_speech must resume microphone")
            self.assertEqual(svc._state, "idle")

            # 3. 语音指令“别说了”在 reply 中直接静默停止，绝不发给云端、不调用 TTS
            calls_before = cloud_calls
            tts_before = len(tts.calls)
            r_voice = await svc.reply("别说了")
            self.assertIsNotNone(r_voice)
            self.assertEqual(r_voice["intent"], "stop_speech")
            self.assertEqual(cloud_calls, calls_before, "stop_speech voice command must not hit cloud")
            self.assertEqual(len(tts.calls), tts_before, "stop_speech must not synthesize TTS")
        finally:
            player.close()

    async def test_barge_in_during_tts_playback_with_echo_handling(self) -> None:
        # 1. 能量回声门限：播放电平升高时动态抬高阈值，轻微回声不触发，用户大声插话能触发
        vad = make_vad(min_rms=300.0, initial_noise_rms=100.0)
        base_thr = vad.threshold
        vad.update_playback_level(0.5)  # 模拟扬声器播放中等音量
        self.assertGreater(vad.threshold, base_thr * 2.0)

        # 2. 文本回声过滤：播放期间 barge-in 识别到刚播出的 TTS 句子片段应被丢弃
        cloud_calls: list[str] = []

        class RecordingBridge:
            async def chat(self, text: str):
                cloud_calls.append(text)
                yield {"type": "delta", "text": "收到你的新问题啦！"}
                yield {"type": "done", "emotion": "happy", "action": None}

        player = vs.AudioPlayer(FakeBackend()).start()
        svc = vs.VoiceService(
            asr=FakeASR("今天天气真不错呀"),
            bridge=RecordingBridge(),  # type: ignore[arg-type]
            mode="cloud",
            tts=FakeTTS(audio_ms=50),
            player=player,
            whitelist=AppWhitelist.from_config({"apps": {}}),
            vad=make_vad(),
            text_echo_guard=True,
        )
        try:
            svc._record_spoken_text("主人你好呀，今天天气真不错呀，出去逛逛吧。")
            self.assertTrue(svc._is_playback_echo_text("今天天气真不错呀"))
            # 显式打断指令即使恰好出现在播报词里也绝不被回声过滤吞掉
            svc._record_spoken_text("你说停我就停")
            self.assertFalse(svc._is_playback_echo_text("停"))

            # 模拟播放期间触发的 barge-in，ASR 识别出回声片段 -> 丢弃不发云端
            sess = svc.asr.start_session()
            sess.feed(tone(400))
            await svc._handle_utterance(sess, svc._gen, from_playback_barge_in=True)
            self.assertEqual(cloud_calls, [], "playback echo text must be ignored")
        finally:
            player.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
