# test_shell.py
"""
包3 桌宠壳与本地 WebSocket 协议离线测试 + 前端静态契约校验。
所有连接仅发生在 127.0.0.1 随机端口，无需外网、无需麦克风/GPU、无需安装 npm 依赖。

运行：python -m unittest -v test_shell
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from typing import Any

import websockets

import shell_ws
import voice_service as vs
from bridge_server import BridgeServer, Delta, Done
from test_voice import FakeASR, FakeTTS, PopenRecorder, make_vad, silence, tone
from whitelist import AppWhitelist

HERE = os.path.dirname(os.path.abspath(__file__))
SHELL_DIR = os.path.join(HERE, "shell")
WEB_DIR = os.path.join(SHELL_DIR, "web")


class LevelFakeBackend(vs.OutputBackend):
    """模拟扬声器并在播放期间回调非零 on_level，验证音量电平实时推送。"""

    def play(self, samples, sample_rate, stop_event, on_level) -> None:
        levels = [0.22, 0.58, 0.35]
        for lv in levels:
            if stop_event.is_set():
                return
            if on_level is not None:
                on_level(lv)
            time.sleep(0.015)


class TestShellWSProtocol(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.srv = await shell_ws.ShellWSServer(host="127.0.0.1", port=0).start()
        self.url = f"ws://127.0.0.1:{self.srv.port}"

    async def asyncTearDown(self) -> None:
        await self.srv.stop()

    async def test_hello_snapshot_and_events(self) -> None:
        self.srv.publish_emotion("happy")
        await asyncio.sleep(0.02)

        async with websockets.connect(self.url) as ws:
            hello = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
            self.assertEqual(hello["type"], "hello")
            self.assertEqual(hello["protocol"], 1)
            self.assertEqual(hello["emotion"], "happy")
            self.assertEqual(hello["state"], "idle")
            self.assertEqual(hello["level"], 0.0)
            self.assertIs(hello["mic_paused"], False)

            # 心跳往返
            await ws.send(json.dumps({"type": "ping"}))
            pong = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
            self.assertEqual(pong["type"], "pong")

            # 合法情绪 shy 应原样透传
            self.srv.publish_emotion("shy")
            shy_msg = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
            self.assertEqual(shy_msg, {"type": "emotion", "emotion": "shy"})

            # 非法情绪自动降级为 calm
            self.srv.publish_emotion("unknown_mood")
            emo_msg = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
            self.assertEqual(emo_msg, {"type": "emotion", "emotion": "calm"})

            # 推送非零音量时自动切入 speaking 状态，归零时只发一次 0.0
            self.srv.publish_level(0.64)
            m1 = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
            m2 = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
            self.assertEqual(m1, {"type": "state", "state": "speaking"})
            self.assertEqual(m2, {"type": "level", "level": 0.64})

            self.srv.publish_level(0.0)
            self.srv.publish_level(0.0)  # 第二次重复 0.0 应被去重
            m3 = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
            self.assertEqual(m3, {"type": "level", "level": 0.0})

            self.srv.publish_state("idle")
            m4 = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
            self.assertEqual(m4, {"type": "state", "state": "idle"})

    async def test_mic_pause_control_and_snapshot(self) -> None:
        calls: list[bool] = []
        self.srv.set_mic_pause_handler(lambda p: (calls.append(p), p)[1])

        async with websockets.connect(self.url) as ws1, websockets.connect(self.url) as ws2:
            h1 = json.loads(await asyncio.wait_for(ws1.recv(), 2.0))
            h2 = json.loads(await asyncio.wait_for(ws2.recv(), 2.0))
            self.assertIs(h1["mic_paused"], False)
            self.assertIs(h2["mic_paused"], False)

            # 非法类型应被忽略
            await ws1.send(json.dumps({"type": "mic", "paused": "yes"}))
            await asyncio.sleep(0.03)
            self.assertEqual(calls, [])

            # 暂停广播给所有已连接客户端
            await ws1.send(json.dumps({"type": "mic", "paused": True}))
            self.assertEqual(json.loads(await asyncio.wait_for(ws1.recv(), 2.0)), {"type": "mic", "paused": True})
            self.assertEqual(json.loads(await asyncio.wait_for(ws2.recv(), 2.0)), {"type": "mic", "paused": True})
            self.assertEqual(calls, [True])

            # 新连接客户端在 hello 中拿到最新暂停状态
            async with websockets.connect(self.url) as ws3:
                h3 = json.loads(await asyncio.wait_for(ws3.recv(), 2.0))
                self.assertIs(h3["mic_paused"], True)

            # 恢复
            await ws2.send(json.dumps({"type": "mic", "paused": False}))
            self.assertEqual(json.loads(await asyncio.wait_for(ws1.recv(), 2.0)), {"type": "mic", "paused": False})
            self.assertEqual(json.loads(await asyncio.wait_for(ws2.recv(), 2.0)), {"type": "mic", "paused": False})
            self.assertEqual(calls, [True, False])

    async def test_stop_speech_control_via_shell_ws(self) -> None:
        stopped_sources: list[str] = []
        self.srv.set_stop_speech_handler(lambda src: stopped_sources.append(src))

        async with websockets.connect(self.url) as ws:
            _hello = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
            await ws.send(json.dumps({"type": "stop_speech", "source": "hotkey"}))
            ack = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
            self.assertEqual(ack, {"type": "speech_stopped", "source": "hotkey"})
            self.assertEqual(stopped_sources, ["hotkey"])


class TestVoiceServiceToShellIntegration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.token = secrets.token_urlsafe(18)

        async def handler(text: str, session_id: str):
            yield Delta("你好呀主人，今天真开心！")
            yield Done(emotion="excited", action=None)

        self.bridge_srv = BridgeServer(
            host="127.0.0.1", port=0, generate_reply=handler, auth_token=self.token, require_auth=True
        )
        await self.bridge_srv.start()
        self.shell_srv = await shell_ws.ShellWSServer(host="127.0.0.1", port=0).start()

    async def asyncTearDown(self) -> None:
        await self.shell_srv.stop()
        await self.bridge_srv.stop()

    async def test_full_pipeline_drives_shell_events(self) -> None:
        bridge_client = vs.BridgeClient(f"ws://127.0.0.1:{self.bridge_srv.port}", self.token)
        player = vs.AudioPlayer(LevelFakeBackend()).start()
        self.addCleanup(player.close)
        wl = AppWhitelist.from_config({"apps": {}}, popen=PopenRecorder())
        svc = vs.VoiceService(
            asr=FakeASR("你好"),
            bridge=bridge_client,
            tts=FakeTTS(audio_ms=80),
            player=player,
            whitelist=wl,
            vad=make_vad(),
            min_utterance_ms=300,
        )
        vs.attach_shell_ws(svc, self.shell_srv)

        received: list[dict[str, Any]] = []
        async with websockets.connect(f"ws://127.0.0.1:{self.shell_srv.port}") as ws:
            received.append(json.loads(await asyncio.wait_for(ws.recv(), 2.0)))

            pcm = silence(400) + tone(900) + silence(900)
            step = svc.vad.frame_bytes
            for off in range(0, len(pcm), step):
                await svc.feed_audio(pcm[off:off + step])
            await svc.wait_reply()
            await asyncio.to_thread(svc.player.wait_idle, 3.0)
            await asyncio.sleep(0.08)

            while True:
                try:
                    msg = json.loads(await asyncio.wait_for(ws.recv(), 0.1))
                    received.append(msg)
                except asyncio.TimeoutError:
                    break

        await bridge_client.close()

        states = [m["state"] for m in received if m["type"] == "state"]
        emotions = [m["emotion"] for m in received if m["type"] == "emotion"]
        levels = [m["level"] for m in received if m["type"] == "level"]

        self.assertIn("listening", states)
        self.assertIn("thinking", states)
        self.assertIn("speaking", states)
        self.assertEqual(states[-1], "idle")
        self.assertEqual(emotions, ["excited"])
        self.assertTrue(any(lv > 0.2 for lv in levels))
        self.assertEqual(levels[-1], 0.0)

    async def test_mic_pause_resume_via_shell_ws(self) -> None:
        bridge_client = vs.BridgeClient(f"ws://127.0.0.1:{self.bridge_srv.port}", self.token)
        await bridge_client.connect()
        asr = FakeASR("你好")
        player = vs.AudioPlayer(LevelFakeBackend()).start()
        self.addCleanup(player.close)
        wl = AppWhitelist.from_config({"apps": {}}, popen=PopenRecorder())
        svc = vs.VoiceService(
            asr=asr,
            bridge=bridge_client,
            tts=FakeTTS(audio_ms=60),
            player=player,
            whitelist=wl,
            vad=make_vad(),
            min_utterance_ms=300,
        )
        vs.attach_shell_ws(svc, self.shell_srv)

        async with websockets.connect(f"ws://127.0.0.1:{self.shell_srv.port}") as ws:
            hello = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
            self.assertIs(hello["mic_paused"], False)

            # 通过 shell WS 暂停麦克风
            await ws.send(json.dumps({"type": "mic", "paused": True}))
            mic_on = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
            self.assertEqual(mic_on, {"type": "mic", "paused": True})
            self.assertTrue(svc.mic_paused)
            self.assertTrue(bridge_client.connected)

            # 暂停期间喂入语音不得触发 ASR
            pcm = silence(400) + tone(900) + silence(900)
            step = svc.vad.frame_bytes
            for off in range(0, len(pcm), step):
                await svc.feed_audio(pcm[off:off + step])
            await asyncio.sleep(0.05)
            self.assertEqual(asr.bytes_fed, 0)
            self.assertTrue(bridge_client.connected)

            # 通过 shell WS 恢复麦克风
            await ws.send(json.dumps({"type": "mic", "paused": False}))
            mic_off = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
            self.assertEqual(mic_off, {"type": "mic", "paused": False})
            self.assertFalse(svc.mic_paused)

            # 恢复后正常处理语音并完成回复
            for off in range(0, len(pcm), step):
                await svc.feed_audio(pcm[off:off + step])
            await svc.wait_reply()
            await asyncio.to_thread(svc.player.wait_idle, 3.0)
            self.assertGreater(asr.bytes_fed, 0)

        await bridge_client.close()


class TestShellStaticWebServer(unittest.TestCase):
    def setUp(self) -> None:
        self.web_srv = shell_ws.ShellWebServer(web_root=WEB_DIR, host="127.0.0.1", port=0).start()
        self.base = f"http://127.0.0.1:{self.web_srv.port}"
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def tearDown(self) -> None:
        self.web_srv.stop()

    def _get(self, path: str) -> tuple[int, bytes]:
        try:
            with self.opener.open(self.base + path, timeout=3.0) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    def test_serves_shared_html_and_blocks_traversal(self) -> None:
        status, html = self._get("/")
        self.assertEqual(status, 200)
        self.assertIn(b"pet-stage", html)

        status_js, js = self._get("/pet-avatar.js")
        self.assertEqual(status_js, 200)
        self.assertIn(b"createPlaceholderRenderer", js)

        # 路径穿越与上层敏感文件必须被拒绝
        for forbidden in ("/../main.js", "/../../config.example.json", "/../../voice_service.py"):
            code, _ = self._get(forbidden)
            self.assertIn(code, (403, 404), forbidden)

    def test_serves_sample_motion_manifest_and_webm_mime(self) -> None:
        status, body = self._get("/motions/sample/manifest.json")
        self.assertEqual(status, 200)
        manifest = json.loads(body.decode("utf-8"))
        self.assertEqual(manifest["pack_id"], "sample")
        self.assertTrue(len(manifest["clips"]) >= 9)

        # 使用临时目录验证 .webm 静态资源放行与 video/webm MIME
        with tempfile.TemporaryDirectory() as tmpdir:
            clip_path = os.path.join(tmpdir, "dummy.webm")
            with open(clip_path, "wb") as f:
                f.write(b"\x1a\x45\xdf\xa3")
            srv = shell_ws.ShellWebServer(web_root=tmpdir, host="127.0.0.1", port=0).start()
            try:
                with self.opener.open(f"http://127.0.0.1:{srv.port}/dummy.webm", timeout=3.0) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers.get("Content-Type"), "video/webm")
                    self.assertEqual(resp.read(), b"\x1a\x45\xdf\xa3")
            finally:
                srv.stop()


class TestStaticContracts(unittest.TestCase):
    def test_package_json_has_pinned_electron_and_start(self) -> None:
        pkg_path = os.path.join(SHELL_DIR, "package.json")
        with open(pkg_path, "r", encoding="utf-8") as f:
            pkg = json.load(f)
        self.assertIn("start", pkg.get("scripts", {}))
        electron_ver = pkg.get("devDependencies", {}).get("electron") or pkg.get("dependencies", {}).get("electron")
        self.assertIsInstance(electron_ver, str)
        self.assertRegex(electron_ver, r"^\d+\.\d+\.\d+$", "Electron version must be strictly pinned")

    def test_shared_web_has_no_electron_apis_or_remote_urls(self) -> None:
        forbidden_electron = re.compile(r"\b(ipcRenderer|contextBridge|BrowserWindow|require\s*\()\b")
        remote_url = re.compile(r"https?://(?!127\.0\.0\.1|localhost)", re.IGNORECASE)

        web_files = (
            "index.html",
            "styles.css",
            "motion-loader.js",
            "animation-state-machine.js",
            "pet-avatar.js",
            "menu-layout.js",
            "ws-client.js",
            "app.js",
        )
        for fname in web_files:
            fpath = os.path.join(WEB_DIR, fname)
            self.assertTrue(os.path.isfile(fpath), f"missing {fname}")
            with open(fpath, "r", encoding="utf-8") as f:
                content = f.read()
            self.assertIsNone(forbidden_electron.search(content), f"Electron/Node API leaked in {fname}")
            self.assertIsNone(remote_url.search(content), f"Remote URL found in {fname}")

    def test_mouth_overlay_removed_and_mic_toggle_present(self) -> None:
        with open(os.path.join(WEB_DIR, "pet-avatar.js"), "r", encoding="utf-8") as f:
            avatar_js = f.read()
        self.assertNotIn("pet-mouth-overlay", avatar_js)
        self.assertNotIn("pet-mouth-cavity", avatar_js)
        self.assertIn("EMOTION_ASSETS", avatar_js)
        self.assertIn("setMouthLevel", avatar_js)

        with open(os.path.join(WEB_DIR, "styles.css"), "r", encoding="utf-8") as f:
            styles = f.read()
        self.assertNotIn(".pet-mouth-overlay", styles)
        self.assertIn("@keyframes pet-breathe", styles)

        with open(os.path.join(WEB_DIR, "index.html"), "r", encoding="utf-8") as f:
            html = f.read()
        self.assertIn('id="btn-mic"', html)

        with open(os.path.join(WEB_DIR, "ws-client.js"), "r", encoding="utf-8") as f:
            ws_js = f.read()
        self.assertIn("setMicPaused", ws_js)
        self.assertIn('case "mic":', ws_js)

        with open(os.path.join(WEB_DIR, "app.js"), "r", encoding="utf-8") as f:
            app_js = f.read()
        self.assertIn("onMicPaused", app_js)
        self.assertIn("setMicPaused", app_js)

    def test_pet_resize_controls_and_persistence_contracts(self) -> None:
        with open(os.path.join(SHELL_DIR, "main.js"), "r", encoding="utf-8") as f:
            main_js = f.read()
        self.assertIn("pet:set-scale", main_js)
        self.assertIn("pet-shell-state.json", main_js)
        self.assertIn("getWindowSize", main_js)
        self.assertIn("setWindowScale", main_js)
        self.assertNotIn("config.json", main_js)

        with open(os.path.join(SHELL_DIR, "preload.js"), "r", encoding="utf-8") as f:
            preload_js = f.read()
        self.assertIn("setScale", preload_js)
        self.assertIn("pet:set-scale", preload_js)

        with open(os.path.join(WEB_DIR, "index.html"), "r", encoding="utf-8") as f:
            html = f.read()
        # 外部 +/- 按钮已彻底移除，改为菜单内滑块
        self.assertNotIn('id="btn-size-down"', html)
        self.assertNotIn('id="btn-size-up"', html)
        self.assertIn('id="btn-stop-speech"', html)
        self.assertIn('id="chk-skill-remember"', html)
        self.assertIn("以后直接打开", html)

        with open(os.path.join(WEB_DIR, "styles.css"), "r", encoding="utf-8") as f:
            styles = f.read()
        self.assertIn("@media (max-width: 260px)", styles)
        self.assertIn("flex-wrap: wrap;", styles)
        self.assertIn(".scale-slider-input", styles)
        self.assertIn(".stop-speech-btn", styles)

        with open(os.path.join(WEB_DIR, "app.js"), "r", encoding="utf-8") as f:
            app_js = f.read()
        self.assertIn("pet_scale_v1", app_js)
        self.assertIn("e.ctrlKey", app_js)
        self.assertIn("host.setScale", app_js)
        self.assertIn("menu-scale-slider", app_js)
        self.assertIn("scale-icon-minus", app_js)
        self.assertIn("scale-icon-plus", app_js)
        self.assertIn("triggerStopSpeech", app_js)

    def test_motion_pack_sample_manifest_and_design_doc(self) -> None:
        manifest_path = os.path.join(WEB_DIR, "motions", "sample", "manifest.json")
        readme_path = os.path.join(WEB_DIR, "motions", "sample", "README.md")
        design_path = os.path.join(HERE, "SKILL-SYSTEM-DESIGN.md")

        self.assertTrue(os.path.isfile(manifest_path))
        self.assertTrue(os.path.isfile(readme_path))
        self.assertTrue(os.path.isfile(design_path))

        with open(manifest_path, "r", encoding="utf-8") as f:
            manifest = json.load(f)
        self.assertEqual(manifest.get("schema_version"), 1)
        self.assertEqual(manifest.get("pack_id"), "sample")
        clips = manifest.get("clips")
        self.assertIsInstance(clips, list)
        expected_states = {
            "idle", "listening", "thinking", "speaking",
            "happy", "sad", "sleepy", "excited", "calm",
        }
        covered_states = {c.get("state") for c in clips}
        self.assertTrue(expected_states.issubset(covered_states), f"missing states: {expected_states - covered_states}")
        for clip in clips:
            self.assertTrue(clip["file"].endswith(".webm"))
            self.assertNotIn("..", clip["file"])
            self.assertGreater(clip["weight"], 0)
            self.assertIsInstance(clip["loop"], bool)

        with open(design_path, "r", encoding="utf-8") as f:
            doc = f.read()
        for keyword in ("expression", "read_only", "sensitive", "electron-builder", "GPT-SoVITS", "AstrBot"):
            self.assertIn(keyword, doc)

    def test_electron_motion_manifest_bridge_and_offline_webm_contracts(self) -> None:
        with open(os.path.join(SHELL_DIR, "main.js"), "r", encoding="utf-8") as f:
            main_js = f.read()
        self.assertIn("pet:load-motion-manifest", main_js)
        self.assertIn("loadMotionManifestSafe", main_js)
        self.assertIn("motionsRoot", main_js)

        with open(os.path.join(SHELL_DIR, "preload.js"), "r", encoding="utf-8") as f:
            preload_js = f.read()
        self.assertIn("loadMotionManifest", preload_js)
        self.assertIn("pet:load-motion-manifest", preload_js)

        with open(os.path.join(WEB_DIR, "motion-loader.js"), "r", encoding="utf-8") as f:
            loader_js = f.read()
        self.assertIn("loadMotionManifest", loader_js)

        with open(os.path.join(WEB_DIR, "pet-avatar.js"), "r", encoding="utf-8") as f:
            avatar_js = f.read()
        self.assertIn("video.autoplay = true;", avatar_js)
        self.assertNotIn('decision.fallback === "png" || !isOnline', avatar_js)

        # 验证现有 6 个透明 WebM 片段均存在于磁盘且被 sample manifest 引用
        expected_clips = {
            "idle_calm_01.webm",
            "listening_focus_01.webm",
            "emotion_happy_01.webm",
            "emotion_excited_01.webm",
            "emotion_sleepy_01.webm",
            "emotion_calm_01.webm",
        }
        clips_dir = os.path.join(WEB_DIR, "motions", "sample", "clips")
        for fname in expected_clips:
            self.assertTrue(os.path.isfile(os.path.join(clips_dir, fname)), f"missing clip {fname}")
        with open(os.path.join(WEB_DIR, "motions", "sample", "manifest.json"), "r", encoding="utf-8") as f:
            manifest = json.load(f)
        manifest_files = {os.path.basename(c["file"]) for c in manifest["clips"]}
        self.assertTrue(expected_clips.issubset(manifest_files))
        # 验证 manifest 中声明的每一个 WebM 文件都真实存在于磁盘，杜绝 404 回退 PNG
        sample_root = os.path.join(WEB_DIR, "motions", "sample")
        for clip in manifest["clips"]:
            abs_clip = os.path.join(sample_root, clip["file"].replace("/", os.sep))
            self.assertTrue(os.path.isfile(abs_clip), f"manifest clip missing on disk: {clip['file']}")

    def test_manual_motion_menu_and_tray_contracts(self) -> None:
        with open(os.path.join(WEB_DIR, "index.html"), "r", encoding="utf-8") as f:
            html = f.read()
        self.assertIn('id="motion-menu"', html)
        self.assertIn('role="menu"', html)

        with open(os.path.join(WEB_DIR, "styles.css"), "r", encoding="utf-8") as f:
            styles = f.read()
        self.assertIn(".motion-menu", styles)
        self.assertIn("overflow-y: auto;", styles)
        self.assertIn("max-height: calc(100vh - 12px);", styles)

        with open(os.path.join(WEB_DIR, "app.js"), "r", encoding="utf-8") as f:
            app_js = f.read()
        for token in (
            "openMotionMenu",
            "closeMotionMenu",
            "clampMotionMenuPosition",
            "getManualMenuItems",
            "playClipById",
            "clearManualClip",
            "恢复自动",
            '"Escape"',
            "onManualMotion",
            "contextmenu",
        ):
            self.assertIn(token, app_js)

        with open(os.path.join(SHELL_DIR, "preload.js"), "r", encoding="utf-8") as f:
            preload_js = f.read()
        self.assertIn("onManualMotion", preload_js)
        self.assertIn("pet:manual-motion", preload_js)

        with open(os.path.join(SHELL_DIR, "main.js"), "r", encoding="utf-8") as f:
            main_js = f.read()
        self.assertIn("buildManualMotionSubmenu", main_js)
        self.assertIn("pet:manual-motion", main_js)
        self.assertIn("恢复自动", main_js)
        expected_labels = (
            "待机行礼",
            "伸懒腰",
            "专注倾听",
            "开心跳",
            "咯咯笑",
            "兴奋挥手",
            "害羞",
            "傲娇噘嘴",
            "打哈欠",
            "打盹",
            "平静转圈",
            "思考照镜子",
            "吓一跳",
        )
        for label in expected_labels:
            self.assertIn(label, main_js)
        self.assertNotIn("config.json", main_js)

        with open(os.path.join(WEB_DIR, "pet-avatar.js"), "r", encoding="utf-8") as f:
            avatar_js = f.read()
        self.assertIn('decision.reason !== "manual_select"', avatar_js)

    def test_context_menu_hover_submenu_and_quit_contracts(self) -> None:
        design_path = os.path.join(HERE, "MENU-DESIGN.md")
        self.assertTrue(os.path.isfile(design_path), "missing MENU-DESIGN.md")
        with open(design_path, "r", encoding="utf-8") as f:
            design_doc = f.read()
        for kw in ("切换动作", "暂停语音", "恢复语音", "放大", "缩小", "恢复", "穿透", "设置", "退出", "翻转"):
            self.assertIn(kw, design_doc)

        with open(os.path.join(SHELL_DIR, "main.js"), "r", encoding="utf-8") as f:
            main_js = f.read()
        self.assertIn("pet:quit", main_js)
        self.assertIn("app.quit()", main_js)
        self.assertNotIn("config.json", main_js)

        with open(os.path.join(SHELL_DIR, "preload.js"), "r", encoding="utf-8") as f:
            preload_js = f.read()
        self.assertIn("quit()", preload_js)
        self.assertIn("pet:quit", preload_js)

        with open(os.path.join(WEB_DIR, "index.html"), "r", encoding="utf-8") as f:
            html = f.read()
        for token in (
            'id="context-menu-main"',
            'id="motion-submenu-bridge"',
            'id="motion-submenu"',
            'src="./menu-layout.js"',
            'id="btn-mic"',
            'id="btn-stop-speech"',
            'id="btn-passthrough"',
            'id="status-badge"',
        ):
            self.assertIn(token, html)
        self.assertNotIn('id="btn-size-down"', html)
        self.assertNotIn('id="btn-size-up"', html)

        with open(os.path.join(WEB_DIR, "styles.css"), "r", encoding="utf-8") as f:
            styles = f.read()
        for token in (
            ".context-menu-panel",
            ".context-submenu",
            ".submenu-hover-bridge",
            ".is-submenu-open",
            ".is-danger",
            ".scale-slider-row",
            ".scale-slider-input",
        ):
            self.assertIn(token, styles)

        with open(os.path.join(WEB_DIR, "app.js"), "r", encoding="utf-8") as f:
            app_js = f.read()
        for token in (
            "切换动作",
            "停止说话（闭嘴）",
            "暂停语音",
            "恢复语音",
            "桌宠大小",
            "menu-scale-slider",
            "穿透: 开",
            "穿透: 关",
            "设置",
            "退出",
            "host.quit()",
            "openMotionSubmenu",
            "closeMotionSubmenu",
            "positionMotionSubmenu",
            "computeSubmenuPosition",
            "computeBridgeRect",
            "shouldKeepSubmenuOpen",
            "SUBMENU_CLOSE_DELAY_MS",
            'setAttribute("data-side"',
            "mouseenter",
            "mouseleave",
        ):
            self.assertIn(token, app_js)


class TestMotionLoaderAndStateMachine(unittest.TestCase):
    def test_motion_loader_and_state_machine_behaviors(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node runtime not available")

        js_script = r"""
const assert = require("assert");
const fs = require("fs");
const path = require("path");

const webDir = process.env.PET_WEB_DIR;
const loader = require(path.join(webDir, "motion-loader.js"));
const fsm = require(path.join(webDir, "animation-state-machine.js"));

// 1. 路径安全校验
assert.strictEqual(loader.isSafeClipFile("clips/idle_01.webm"), true);
assert.strictEqual(loader.isSafeClipFile("../secret.webm"), false);
assert.strictEqual(loader.isSafeClipFile("/abs/path.webm"), false);
assert.strictEqual(loader.isSafeClipFile("https://example.com/a.webm"), false);
assert.strictEqual(loader.isSafeClipFile("clips/video.mp4"), false);

// 2. 加载真实 sample manifest 并规范化
const rawManifest = JSON.parse(
  fs.readFileSync(path.join(webDir, "motions", "sample", "manifest.json"), "utf8")
);
const pack = loader.normalizeManifest(rawManifest, "sample", "./motions");
assert.strictEqual(pack.ok, true);
assert.strictEqual(pack.fallback, "webm");
assert.ok(pack.clips.length >= 9);

// 3. 失败加载优雅回退 PNG
(async () => {
  const missingPack = await loader.loadMotionPack("nonexistent", {
    fetcher: async () => ({ ok: false, status: 404 }),
  });
  assert.strictEqual(missingPack.ok, false);
  assert.strictEqual(missingPack.fallback, "png");
  assert.deepStrictEqual(missingPack.clips, []);

  // 3b. Electron host IPC 读取 manifest 优先（避免 file:// fetch 受限）
  const hostPack = await loader.loadMotionPack("sample", {
    host: {
      loadMotionManifest: async (id) => {
        assert.strictEqual(id, "sample");
        return rawManifest;
      },
    },
  });
  assert.strictEqual(hostPack.ok, true);
  assert.strictEqual(hostPack.fallback, "webm");
  assert.ok(hostPack.clips.some((c) => c.id === "idle_calm_01"));

  // 4. 状态机：离线播放 idle WebM、9 态、权重、冷却、点击/拖拽、自动回 idle、片段失败回退 PNG
  let fakeNow = 10000;
  let timers = new Map();
  let nextTimerId = 1;
  const decisions = [];

  const sm = fsm.createAnimationStateMachine({
    now: () => fakeNow,
    rng: () => 0.1,
    setTimer: (fn, ms) => {
      const id = nextTimerId++;
      timers.set(id, { fn, ms });
      return id;
    },
    clearTimer: (id) => timers.delete(id),
    onTransition: (d) => decisions.push(d),
  });

  // 构造可控测试动作包（含同状态双片段验证冷却）
  const customPack = loader.normalizeManifest({
    schema_version: 1,
    pack_id: "unit",
    default_crossfade_ms: 180,
    clips: [
      { id: "idle_a", file: "clips/idle_a.webm", state: "idle", emotions: ["calm"], loop: true, weight: 10, duration_ms: 2000, cooldown_ms: 5000 },
      { id: "idle_b", file: "clips/idle_b.webm", state: "idle", emotions: ["calm"], loop: true, weight: 1, duration_ms: 2000, cooldown_ms: 5000 },
      { id: "listen_1", file: "clips/listen_1.webm", state: "listening", emotions: ["calm"], loop: true, weight: 10, duration_ms: 2000 },
      { id: "think_1", file: "clips/think_1.webm", state: "thinking", emotions: ["calm"], loop: true, weight: 10, duration_ms: 2000 },
      { id: "speak_1", file: "clips/speak_1.webm", state: "speaking", emotions: ["calm"], loop: true, weight: 10, duration_ms: 2000 },
      { id: "happy_click", file: "clips/happy_click.webm", state: "happy", emotions: ["happy"], triggers: ["click"], loop: false, weight: 10, duration_ms: 1500, cooldown_ms: 3000 },
      { id: "sad_1", file: "clips/sad_1.webm", state: "sad", emotions: ["sad"], loop: false, weight: 10, duration_ms: 1500 },
      { id: "sleepy_1", file: "clips/sleepy_1.webm", state: "sleepy", emotions: ["sleepy"], loop: true, weight: 10, duration_ms: 2000 },
      { id: "excited_drag", file: "clips/excited_drag.webm", state: "excited", emotions: ["excited"], triggers: ["drag"], loop: true, weight: 10, duration_ms: 2000 },
      { id: "calm_1", file: "clips/calm_1.webm", state: "calm", emotions: ["calm"], loop: true, weight: 10, duration_ms: 2000 },
    ],
  }, "unit", "./motions");

  sm.setMotionPack(customPack);
  // 离线状态仍应播放 idle WebM 循环动画（语音服务暂停不影响待机动画）
  const dOfflineInit = sm.getSnapshot();
  assert.strictEqual(dOfflineInit.online, false);
  assert.strictEqual(dOfflineInit.state, "idle");
  assert.strictEqual(dOfflineInit.fallback, "webm");
  assert.strictEqual(dOfflineInit.clip.id, "idle_a");

  // 离线期间情绪切换、点击与拖拽不破坏 idle 状态，仍保持 WebM
  assert.strictEqual(sm.setEmotion("happy").state, "idle");
  assert.strictEqual(sm.triggerClick().state, "idle");
  assert.strictEqual(sm.setDragging(true).state, "idle");
  assert.strictEqual(sm.getSnapshot().fallback, "webm");

  // 上线进入 idle（idle_a 仍在冷却内或重新选取可用 idle 片段）
  fakeNow += 6000;
  const dOnline = sm.setOnline(true);
  assert.strictEqual(dOnline.state, "idle");
  assert.strictEqual(dOnline.clip.id, "idle_a");
  assert.strictEqual(dOnline.crossfadeMs, 180);

  // 在线时切换语音态后掉线，应回到 idle 并继续播放 WebM 而非回退 PNG
  assert.strictEqual(sm.setVoiceState("listening").clip.id, "listen_1");
  const dDropped = sm.setOnline(false);
  assert.strictEqual(dDropped.online, false);
  assert.strictEqual(dDropped.state, "idle");
  assert.strictEqual(dDropped.fallback, "webm");
  assert.ok(dDropped.clip && (dDropped.clip.id === "idle_a" || dDropped.clip.id === "idle_b"));

  // 重新上线继续验证完整语音态与情绪切换
  fakeNow += 6000;
  sm.setOnline(true);

  // 语音状态切换
  assert.strictEqual(sm.setVoiceState("listening").clip.id, "listen_1");
  assert.strictEqual(sm.setVoiceState("thinking").clip.id, "think_1");
  assert.strictEqual(sm.setVoiceState("speaking").clip.id, "speak_1");

  // 回到 idle，此时 idle_a 仍在 5000ms 冷却期内，应切到 idle_b
  fakeNow += 1000;
  const dIdle2 = sm.setVoiceState("idle");
  assert.strictEqual(dIdle2.state, "idle");
  assert.strictEqual(dIdle2.clip.id, "idle_b");

  // 说话音量自动切入 speaking
  const dLevel = sm.setSpeakingLevel(0.42);
  assert.strictEqual(dLevel.state, "speaking");
  assert.strictEqual(dLevel.clip.id, "speak_1");
  sm.setVoiceState("idle");

  // 情绪状态覆盖（sad / sleepy / calm）
  assert.strictEqual(sm.setEmotion("sad").clip.id, "sad_1");
  assert.strictEqual(sm.setEmotion("sleepy").clip.id, "sleepy_1");
  assert.strictEqual(sm.setEmotion("calm").clip.id, "calm_1");

  // 点击互动 -> 非循环片段 -> 播完自动回归 idle
  const dClick = sm.triggerClick();
  assert.strictEqual(dClick.clip.id, "happy_click");
  assert.strictEqual(timers.size, 1);
  const dEnded = sm.onClipEnded("happy_click");
  assert.strictEqual(dEnded.state, "idle");
  assert.strictEqual(timers.size, 0);

  // 再次点击，通过兜底定时器回归 idle
  fakeNow += 6000;
  sm.triggerClick();
  assert.strictEqual(timers.size, 1);
  const entry = Array.from(timers.values())[0];
  entry.fn();
  assert.strictEqual(sm.getSnapshot().state, "idle");

  // 拖拽开始 -> drag 片段，拖拽结束 -> 回 idle
  const dDragStart = sm.setDragging(true);
  assert.strictEqual(dDragStart.state, "excited");
  assert.strictEqual(dDragStart.clip.id, "excited_drag");
  const dDragEnd = sm.setDragging(false);
  assert.strictEqual(dDragEnd.state, "idle");

  // 片段加载失败回退：把所有 idle/calm 片段都标坏后优雅回退 PNG
  sm.onClipFailed("idle_a");
  sm.onClipFailed("idle_b");
  const dAfterFail = sm.onClipFailed("calm_1");
  assert.strictEqual(dAfterFail.fallback, "png");
  assert.strictEqual(dAfterFail.clip, null);

  sm.destroy();

  // 5. 验证真实 sample manifest：idle 自动轮播 + listening/thinking/speaking 触发 + 语音后触发暂存情绪
  let sNow = 20000;
  let sTimers = new Map();
  let sNextId = 1;
  const smSample = fsm.createAnimationStateMachine({
    now: () => sNow,
    rng: () => 0.25,
    setTimer: (fn, ms) => {
      const id = sNextId++;
      sTimers.set(id, { fn, ms });
      return id;
    },
    clearTimer: (id) => sTimers.delete(id),
  });
  smSample.setMotionPack(pack);
  smSample.setOnline(true);

  const seenIdleIds = new Set([smSample.getSnapshot().clip.id]);
  for (let round = 0; round < 4; round += 1) {
    assert.ok(sTimers.size >= 1, "idle rotation timer should be armed");
    const first = Array.from(sTimers.values())[0];
    sTimers.clear();
    sNow += first.ms + 500;
    first.fn();
    const snap = smSample.getSnapshot();
    assert.strictEqual(snap.fallback, "webm");
    seenIdleIds.add(snap.clip.id);
    if (!snap.clip.loop) {
      smSample.onClipEnded(snap.clip.id);
      seenIdleIds.add(smSample.getSnapshot().clip.id);
    }
  }
  assert.ok(seenIdleIds.size >= 2, `idle should rotate across multiple clips, got ${Array.from(seenIdleIds)}`);

  // listening / thinking / speaking 均命中真实 WebM 片段
  assert.strictEqual(smSample.setVoiceState("listening").clip.id, "listening_focus_01");
  assert.strictEqual(smSample.setVoiceState("thinking").clip.id, "thinking_tilt_01");
  // 回复完成收到 shy 情绪后说话，随后回到 idle 应触发一次 shy 情绪片段
  smSample.setEmotion("shy");
  const dSpeakShy = smSample.setVoiceState("speaking");
  assert.strictEqual(dSpeakShy.state, "speaking");
  assert.strictEqual(dSpeakShy.clip.id, "speaking_shy_01");
  const dAfterSpeak = smSample.setVoiceState("idle");
  assert.strictEqual(dAfterSpeak.state, "shy");
  assert.strictEqual(dAfterSpeak.clip.id, "emotion_shy_01");
  const dBackIdle = smSample.onClipEnded("emotion_shy_01");
  assert.strictEqual(dBackIdle.state, "idle");

  // 6. 验证手动动作菜单列表、去重、友好中文名及手动播放行为
  const menuItems = smSample.getManualMenuItems();
  const menuFiles = menuItems.map((it) => it.file);
  assert.strictEqual(new Set(menuFiles).size, menuFiles.length, "manual menu should deduplicate by file");
  assert.ok(!menuItems.some((it) => /^speaking_/.test(it.id)), "manual menu should exclude speaking_* aliases");
  assert.ok(!menuItems.some((it) => it.id === "idle_calm_02"), "manual menu should exclude idle_calm_02 alias");

  const menuLabels = new Set(menuItems.map((it) => it.label));
  const requiredLabels = [
    "待机行礼",
    "伸懒腰",
    "专注倾听",
    "开心跳",
    "咯咯笑",
    "兴奋挥手",
    "害羞",
    "傲娇噘嘴",
    "打哈欠",
    "打盹",
    "平静转圈",
    "思考照镜子",
    "吓一跳",
  ];
  for (const lbl of requiredLabels) {
    assert.ok(menuLabels.has(lbl), `missing friendly Chinese label: ${lbl}`);
  }

  // 6a. 离线状态下也能手动播放循环片段，且不启动待机自动轮播定时器
  sTimers.clear();
  smSample.setOnline(false);
  const dManualOffline = smSample.playClipById("emotion_calm_01");
  assert.strictEqual(dManualOffline.manual, true);
  assert.strictEqual(dManualOffline.manualClipId, "emotion_calm_01");
  assert.strictEqual(dManualOffline.clip.id, "emotion_calm_01");
  assert.strictEqual(sTimers.size, 0, "manual loop clip must not schedule idle rotation");

  // 6b. 手动播放非循环片段，播完（onClipEnded）后自动清除手动标记并返回 idle
  const dManualOnce = smSample.playClipById("idle_stretch_01");
  assert.strictEqual(dManualOnce.manual, true);
  assert.strictEqual(dManualOnce.clip.id, "idle_stretch_01");
  assert.strictEqual(sTimers.size, 1, "manual one-shot clip should arm return-to-idle fallback timer");
  const dOnceEnded = smSample.onClipEnded("idle_stretch_01");
  assert.strictEqual(dOnceEnded.manual, false);
  assert.strictEqual(dOnceEnded.manualClipId, null);
  assert.strictEqual(dOnceEnded.state, "idle");
  assert.strictEqual(dOnceEnded.fallback, "webm");

  // 6c. 手动播放循环片段，点击“恢复自动”或发生下一次自动状态切换后回到自动模式
  smSample.setOnline(true);
  sTimers.clear();
  const dManualLoop = smSample.playClipById("emotion_sleepy_02");
  assert.strictEqual(dManualLoop.manual, true);
  assert.strictEqual(dManualLoop.clip.id, "emotion_sleepy_02");
  assert.strictEqual(sTimers.size, 0);
  const dAfterState = smSample.setVoiceState("listening");
  assert.strictEqual(dAfterState.manual, false);
  assert.strictEqual(dAfterState.state, "listening");
  assert.strictEqual(dAfterState.clip.id, "listening_focus_01");

  smSample.setVoiceState("idle");
  smSample.playClipById("listening_focus_01");
  assert.strictEqual(smSample.getSnapshot().manual, true);
  const dCleared = smSample.clearManualClip();
  assert.strictEqual(dCleared.manual, false);
  assert.strictEqual(dCleared.manualClipId, null);
  assert.strictEqual(dCleared.state, "idle");

  // 6d. 无效 clipId 不崩溃且不改变当前状态
  const snapBeforeInvalid = smSample.getSnapshot();
  const snapAfterInvalid = smSample.playClipById("nonexistent_clip_xyz");
  assert.strictEqual(snapAfterInvalid.clip.id, snapBeforeInvalid.clip.id);
  assert.strictEqual(snapAfterInvalid.manual, snapBeforeInvalid.manual);

  smSample.destroy();
  console.log("JS_FSM_OK");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
        env = dict(os.environ, PET_WEB_DIR=WEB_DIR)
        proc = subprocess.run(
            [node, "-e", js_script],
            capture_output=True,
            text=True,
            timeout=10,
            env=env,
        )
        self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertIn("JS_FSM_OK", proc.stdout)


class TestMenuLayoutBehavior(unittest.TestCase):
    def test_submenu_edge_flip_and_small_window_clamping(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node runtime not available")

        js_script = r"""
const assert = require("assert");
const path = require("path");
const layout = require(path.join(process.env.PET_WEB_DIR, "menu-layout.js"));

// 1. 常规窗口靠近左侧弹出 -> 子菜单展开在右侧
const mainLeft = layout.computeMainMenuPosition({
  clientX: 20,
  clientY: 40,
  menuWidth: 140,
  menuHeight: 240,
  viewportWidth: 340,
  viewportHeight: 420,
  pad: 6,
});
assert.strictEqual(mainLeft.left, 20);
assert.strictEqual(mainLeft.top, 40);

const subRight = layout.computeSubmenuPosition({
  mainRect: { left: 20, right: 160, top: 40, bottom: 280 },
  triggerRect: { left: 25, right: 155, top: 45, bottom: 72 },
  subWidth: 130,
  subHeight: 220,
  viewportWidth: 340,
  viewportHeight: 420,
  pad: 6,
});
assert.strictEqual(subRight.side, "right");
assert.ok(subRight.left >= 158 && subRight.left + 130 <= 340 - 6);

// 2. 靠近右边缘弹出 -> 右侧空间不足，自动翻转至左侧
const subFlipLeft = layout.computeSubmenuPosition({
  mainRect: { left: 190, right: 330, top: 40, bottom: 280 },
  triggerRect: { left: 195, right: 325, top: 45, bottom: 72 },
  subWidth: 130,
  subHeight: 220,
  viewportWidth: 340,
  viewportHeight: 420,
  pad: 6,
});
assert.strictEqual(subFlipLeft.side, "left");
assert.ok(subFlipLeft.left >= 6 && subFlipLeft.left <= 190);

// 3. 靠近底边缘弹出 -> 纵向钳制在视口内
const subBottom = layout.computeSubmenuPosition({
  mainRect: { left: 20, right: 160, top: 180, bottom: 414 },
  triggerRect: { left: 25, right: 155, top: 360, bottom: 388 },
  subWidth: 130,
  subHeight: 220,
  viewportWidth: 340,
  viewportHeight: 420,
  pad: 6,
});
assert.ok(subBottom.top >= 6 && subBottom.top + 220 <= 420 - 6);

// 4. 最小缩放 0.5x (170x210) 小窗口下主菜单与子菜单均不溢出视口
const smallMain = layout.computeMainMenuPosition({
  clientX: 150,
  clientY: 190,
  menuWidth: 112,
  menuHeight: 260,
  viewportWidth: 170,
  viewportHeight: 210,
  pad: 6,
});
assert.ok(smallMain.left >= 6 && smallMain.left + 112 <= 170 - 6);
assert.strictEqual(smallMain.top, 6);
assert.strictEqual(smallMain.maxHeight, 198);

const smallSub = layout.computeSubmenuPosition({
  mainRect: { left: smallMain.left, right: smallMain.left + 112, top: 6, bottom: 204 },
  triggerRect: { left: smallMain.left + 4, right: smallMain.left + 108, top: 10, bottom: 32 },
  subWidth: 110,
  subHeight: 240,
  viewportWidth: 170,
  viewportHeight: 210,
  pad: 6,
});
assert.ok(smallSub.left >= 6 && smallSub.left + 110 <= 170 - 6);
assert.strictEqual(smallSub.top, 6);
assert.strictEqual(smallSub.maxHeight, 198);

// 5. 桥接矩形覆盖接缝无间隙（右侧与左侧翻转均成立）
const rightMain = { left: 20, right: 160, top: 40, bottom: 280 };
const rightTrigger = { left: 25, right: 155, top: 45, bottom: 72 };
const rightSubRect = { left: 158, right: 288, top: 41, bottom: 261 };
const rightBridge = layout.computeBridgeRect(rightTrigger, rightSubRect, "right", 10);
assert.ok(rightBridge.left <= rightTrigger.right && rightBridge.right >= rightSubRect.left);
assert.ok(rightBridge.width >= 20 && rightBridge.height >= 20);

const leftMain = { left: 190, right: 330, top: 40, bottom: 280 };
const leftTrigger = { left: 195, right: 325, top: 45, bottom: 72 };
const leftSubRect = { left: 62, right: 192, top: 41, bottom: 261 };
const leftBridge = layout.computeBridgeRect(leftTrigger, leftSubRect, "left", 10);
assert.ok(leftBridge.left <= leftSubRect.right && leftBridge.right >= leftTrigger.left);
assert.ok(leftBridge.width >= 20 && leftBridge.height >= 20);

// 6. 斜向安全三角区 & menu+submenu 并集悬停保持（向右展开）
const sRightDiag = layout.shouldKeepSubmenuOpen({
  point: { x: 145, y: 120 }, // 略微掠过下方菜单项，位于斜向安全三角区内
  mainRect: rightMain,
  triggerRect: rightTrigger,
  submenuRect: rightSubRect,
  side: "right",
  anchorPoint: { x: 70, y: 58 },
});
assert.strictEqual(sRightDiag.inSafeTriangle, true);
assert.strictEqual(sRightDiag.keepOpen, true);
assert.strictEqual(sRightDiag.inUnion, true);

const sRightInSub = layout.shouldKeepSubmenuOpen({
  point: { x: 210, y: 150 },
  mainRect: rightMain,
  triggerRect: rightTrigger,
  submenuRect: rightSubRect,
  side: "right",
  anchorPoint: { x: 70, y: 58 },
});
assert.strictEqual(sRightInSub.inSubmenu, true);
assert.strictEqual(sRightInSub.keepOpen, true);

const sRightFarMain = layout.shouldKeepSubmenuOpen({
  point: { x: 40, y: 240 }, // 主菜单底部远端，不在三角区内
  mainRect: rightMain,
  triggerRect: rightTrigger,
  submenuRect: rightSubRect,
  side: "right",
  anchorPoint: { x: 70, y: 58 },
});
assert.strictEqual(sRightFarMain.keepOpen, false);
assert.strictEqual(sRightFarMain.inMain, true);
assert.strictEqual(sRightFarMain.inUnion, true);

const sRightOutside = layout.shouldKeepSubmenuOpen({
  point: { x: 330, y: 380 },
  mainRect: rightMain,
  triggerRect: rightTrigger,
  submenuRect: rightSubRect,
  side: "right",
  anchorPoint: { x: 70, y: 58 },
});
assert.strictEqual(sRightOutside.keepOpen, false);
assert.strictEqual(sRightOutside.inUnion, false);

// 7. 斜向安全三角区（向左翻转展开）
const sLeftDiag = layout.shouldKeepSubmenuOpen({
  point: { x: 205, y: 130 }, // 鼠标从右侧触发项斜向左下方子菜单移动，掠过主菜单左边缘
  mainRect: leftMain,
  triggerRect: leftTrigger,
  submenuRect: leftSubRect,
  side: "left",
  anchorPoint: { x: 270, y: 58 },
});
assert.strictEqual(sLeftDiag.inSafeTriangle, true);
assert.strictEqual(sLeftDiag.keepOpen, true);

// 8. 退化/非法点安全处理
assert.strictEqual(layout.isPointInTriangle({ x: 1, y: 1 }, { x: 0, y: 0 }, { x: 2, y: 0 }, { x: 4, y: 0 }), false);
assert.strictEqual(layout.isPointInRect(null, rightMain, 2), false);

console.log("JS_MENU_LAYOUT_OK");
"""
        env = dict(os.environ, PET_WEB_DIR=WEB_DIR)
        proc = subprocess.run(
            [node, "-e", js_script],
            capture_output=True,
            text=True,
            timeout=10,
            env=env,
        )
        self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertIn("JS_MENU_LAYOUT_OK", proc.stdout)

    def test_disable_motion_static_png_menu_and_state_machine(self) -> None:
        """验证动作菜单中紧邻“恢复自动”新增“关闭动作（静态 PNG，无动画）”及状态机行为。"""
        with open(os.path.join(WEB_DIR, "app.js"), "r", encoding="utf-8") as f:
            app_js = f.read()
        idx_auto = app_js.index('label: "恢复自动"')
        idx_disable = app_js.index('label: "关闭动作"')
        idx_loop = app_js.index('label: "循环播放"')
        self.assertLess(idx_auto, idx_disable)
        self.assertLess(idx_disable, idx_loop)
        self.assertIn("setMotionDisabled(true)", app_js)
        self.assertIn("disableMotion", app_js)

        with open(os.path.join(SHELL_DIR, "main.js"), "r", encoding="utf-8") as f:
            main_js = f.read()
        t_auto = main_js.index("恢复自动（随机轮播全部日常动作）")
        t_disable = main_js.index("关闭动作（静态图，无动作）")
        t_loop = main_js.index("循环播放手动动作")
        self.assertLess(t_auto, t_disable)
        self.assertLess(t_disable, t_loop)
        self.assertIn("pet:set-motion-disabled", main_js)

        with open(os.path.join(SHELL_DIR, "preload.js"), "r", encoding="utf-8") as f:
            preload_js = f.read()
        self.assertIn("setMotionDisabled", preload_js)
        self.assertIn("pet:set-motion-disabled", preload_js)

        with open(os.path.join(WEB_DIR, "pet-avatar.js"), "r", encoding="utf-8") as f:
            avatar_js = f.read()
        self.assertIn("motion-disabled", avatar_js)
        self.assertIn("data-motion-disabled", avatar_js)

        with open(os.path.join(WEB_DIR, "styles.css"), "r", encoding="utf-8") as f:
            styles = f.read()
        self.assertIn(".pet-figure.motion-disabled", styles)
        self.assertIn("animation: none !important;", styles)

        node = shutil.which("node")
        self.assertIsNotNone(node, "node is required to run state machine verification")
        js_script = r"""
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const webDir = process.env.PET_WEB_DIR;
const loader = require(path.join(webDir, "motion-loader.js"));
const sm = require(path.join(webDir, "animation-state-machine.js"));

const rawManifest = JSON.parse(
  fs.readFileSync(path.join(webDir, "motions", "sample", "manifest.json"), "utf8")
);
const pack = loader.normalizeManifest(rawManifest, "sample", "./motions/sample");

const decisions = [];
const machine = sm.createAnimationStateMachine({
  onTransition: (d) => decisions.push(d),
});
machine.setMotionPack(pack);
machine.setOnline(true);
assert.strictEqual(machine.getSnapshot().fallback, "webm");
assert.strictEqual(machine.getSnapshot().motionDisabled, false);

// 开启“关闭动作” -> 立刻切为静态 PNG 且不播放任何动作
const dOff = machine.setMotionDisabled(true);
assert.strictEqual(dOff.motionDisabled, true);
assert.strictEqual(dOff.fallback, "png");
assert.strictEqual(dOff.clip, null);
assert.strictEqual(machine.isMotionDisabled(), true);

// 语音状态变化、情绪变化、点击、拖拽均保持静态 PNG
machine.setVoiceState("listening");
assert.strictEqual(machine.getSnapshot().fallback, "png");
assert.strictEqual(machine.getSnapshot().clip, null);
machine.setVoiceState("speaking");
assert.strictEqual(machine.getSnapshot().fallback, "png");
machine.setVoiceState("idle");
machine.setEmotion("happy");
assert.strictEqual(machine.getSnapshot().fallback, "png");
machine.triggerClick();
assert.strictEqual(machine.getSnapshot().fallback, "png");

// 点击“恢复自动” -> 解除静态模式并恢复 WebM 自动播放
const dAuto = machine.clearManualClip();
assert.strictEqual(dAuto.motionDisabled, false);
assert.strictEqual(dAuto.fallback, "webm");
assert.ok(dAuto.clip && dAuto.clip.id);

// 再次关闭动作后，点播具体动作也会自动退出静态模式
machine.setMotionDisabled(true);
assert.strictEqual(machine.getSnapshot().fallback, "png");
const dPlay = machine.playClipById("emotion_happy_01");
assert.strictEqual(dPlay.motionDisabled, false);
assert.strictEqual(dPlay.fallback, "webm");
assert.strictEqual(dPlay.clip.id, "emotion_happy_01");

machine.destroy();
console.log("JS_DISABLE_MOTION_OK");
"""
        env = dict(os.environ, PET_WEB_DIR=WEB_DIR)
        proc = subprocess.run(
            [node, "-e", js_script],
            capture_output=True,
            text=True,
            timeout=10,
            env=env,
        )
        self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertIn("JS_DISABLE_MOTION_OK", proc.stdout)


class TestFourConsultationIssues(unittest.TestCase):
    """4 项设计专项回归测试：菜单外点/Esc关闭、子菜单侧边不覆盖+翻转、麦非激活保焦点、动作状态机五态流转。"""

    def test_issue1_menu_click_outside_and_esc_close_contracts(self) -> None:
        with open(os.path.join(SHELL_DIR, "preload.js"), "r", encoding="utf-8") as f:
            preload_js = f.read()
        for token in ("setMenuOpen", "pet:menu-open", "onCloseMenu", "pet:close-menu"):
            self.assertIn(token, preload_js)

        with open(os.path.join(SHELL_DIR, "main.js"), "r", encoding="utf-8") as f:
            main_js = f.read()
        for token in (
            "menuOpen:",
            "setMenuOpenState",
            "unregisterMenuEscapeShortcut",
            "ensurePetNonActivating",
            'ipcMain.on("pet:menu-open"',
            'globalShortcut.register("Escape"',
            'globalShortcut.unregister("Escape")',
            'send("pet:close-menu", "blur")',
            'send("pet:close-menu", "escape")',
        ):
            self.assertIn(token, main_js)

        with open(os.path.join(WEB_DIR, "app.js"), "r", encoding="utf-8") as f:
            app_js = f.read()
        for token in (
            "host.setMenuOpen(true)",
            "host.setMenuOpen(false)",
            "host.onCloseMenu",
            "e.target === motionMenu",
        ):
            self.assertIn(token, app_js)

        with open(os.path.join(WEB_DIR, "styles.css"), "r", encoding="utf-8") as f:
            styles = f.read()
        self.assertIn(".motion-menu {\n  position: fixed;\n  inset: 0;\n  z-index: 40;\n  pointer-events: auto;", styles)

    def test_issue2_submenu_side_layout_no_cover_and_edge_flip(self) -> None:
        node = shutil.which("node")
        self.assertIsNotNone(node, "node is required")

        js_script = r"""
const assert = require("assert");
const path = require("path");
const layout = require(path.join(process.env.PET_WEB_DIR, "menu-layout.js"));

// 1. 右侧空间充足：严格分离（gap=4），绝不重叠或覆盖主菜单
const r1 = layout.computeSubmenuPosition({
  mainRect: { left: 10, right: 140, top: 30, bottom: 260 },
  triggerRect: { left: 14, right: 136, top: 36, bottom: 62 },
  subWidth: 140,
  subHeight: 200,
  viewportWidth: 340,
  viewportHeight: 420,
  pad: 6,
  gap: 4,
});
assert.strictEqual(r1.side, "right");
assert.strictEqual(r1.overlapsMain, false);
assert.strictEqual(r1.adjustedMainLeft, null);
assert.strictEqual(r1.left, 144);
assert.ok(r1.left >= 140 + 4, "right submenu must not overlap main panel");

// 2. 主菜单靠右：边缘自动翻转至左侧，严格分离无覆盖
const r2 = layout.computeSubmenuPosition({
  mainRect: { left: 194, right: 334, top: 30, bottom: 260 },
  triggerRect: { left: 198, right: 330, top: 36, bottom: 62 },
  subWidth: 140,
  subHeight: 200,
  viewportWidth: 340,
  viewportHeight: 420,
  pad: 6,
  gap: 4,
});
assert.strictEqual(r2.side, "left");
assert.strictEqual(r2.overlapsMain, false);
assert.strictEqual(r2.adjustedMainLeft, null);
assert.strictEqual(r2.left + 140, 190);
assert.ok(r2.left + 140 <= 194 - 4, "left submenu must not overlap main panel");

// 3. 主菜单居中（340px 窗口，左右单边均不足 150px，但 130+4+150=284 <= 328）：自动平移主菜单避免覆盖
const r3 = layout.computeSubmenuPosition({
  mainRect: { left: 105, right: 235, top: 30, bottom: 260 },
  triggerRect: { left: 109, right: 231, top: 36, bottom: 62 },
  subWidth: 150,
  subHeight: 200,
  viewportWidth: 340,
  viewportHeight: 420,
  pad: 6,
  gap: 4,
});
assert.strictEqual(r3.overlapsMain, false);
assert.strictEqual(typeof r3.adjustedMainLeft, "number");
const newMainRight3 = r3.adjustedMainLeft + 130;
if (r3.side === "right") {
  assert.ok(r3.left >= newMainRight3 + 4, `expected no cover on right: sub=${r3.left} mainRight=${newMainRight3}`);
  assert.ok(r3.left + 150 <= 340 - 6);
} else {
  assert.ok(r3.left + 150 <= r3.adjustedMainLeft - 4, "expected no cover on left");
  assert.ok(r3.left >= 6);
}

// 4. 偏窄窗口（260px 宽，main=128，sub=140，gap=4，availTotal=248 -> sideAvail=116 >= 96）：主菜单贴边+压缩子菜单 maxWidth，仍零覆盖
const r4 = layout.computeSubmenuPosition({
  mainRect: { left: 66, right: 194, top: 20, bottom: 220 },
  triggerRect: { left: 70, right: 190, top: 24, bottom: 48 },
  subWidth: 140,
  subHeight: 180,
  viewportWidth: 260,
  viewportHeight: 320,
  pad: 6,
  gap: 4,
});
assert.strictEqual(r4.overlapsMain, false);
assert.strictEqual(typeof r4.adjustedMainLeft, "number");
assert.ok(r4.maxWidth >= 96 && r4.maxWidth <= 116);
if (r4.side === "right") {
  assert.ok(r4.left >= r4.adjustedMainLeft + 128 + 4);
} else {
  assert.ok(r4.left + r4.maxWidth <= r4.adjustedMainLeft - 4);
}

console.log("JS_SUBMENU_NO_COVER_OK");
"""
        env = dict(os.environ, PET_WEB_DIR=WEB_DIR)
        proc = subprocess.run([node, "-e", js_script], capture_output=True, text=True, timeout=10, env=env)
        self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertIn("JS_SUBMENU_NO_COVER_OK", proc.stdout)

    def test_issue3_mic_toggle_non_activating_focus_contracts(self) -> None:
        with open(os.path.join(SHELL_DIR, "main.js"), "r", encoding="utf-8") as f:
            main_js = f.read()
        self.assertIn("focusable: false,", main_js)
        self.assertIn("showInactive()", main_js)
        self.assertIn("ensurePetNonActivating()", main_js)

        with open(os.path.join(WEB_DIR, "index.html"), "r", encoding="utf-8") as f:
            html = f.read()
        self.assertIn('id="btn-mic"\n          type="button"\n          tabindex="-1"', html)

        with open(os.path.join(WEB_DIR, "app.js"), "r", encoding="utf-8") as f:
            app_js = f.read()
        self.assertIn("bindNonActivatingButton(btnMic)", app_js)
        self.assertIn("btnMic.blur()", app_js)

    def test_issue4_motion_state_machine_five_modes_transitions(self) -> None:
        node = shutil.which("node")
        self.assertIsNotNone(node, "node is required")

        js_script = r"""
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const webDir = process.env.PET_WEB_DIR;
const loader = require(path.join(webDir, "motion-loader.js"));
const fsm = require(path.join(webDir, "animation-state-machine.js"));

const rawManifest = JSON.parse(
  fs.readFileSync(path.join(webDir, "motions", "sample", "manifest.json"), "utf8")
);
const pack = loader.normalizeManifest(rawManifest, "sample", "./motions/sample");

let now = 1000;
const timers = new Map();
let tid = 1;
const sm = fsm.createAnimationStateMachine({
  now: () => now,
  rng: () => 0.2,
  setTimer: (fn, ms) => {
    const id = tid++;
    timers.set(id, { fn, ms });
    return id;
  },
  clearTimer: (id) => timers.delete(id),
});

sm.setMotionPack(pack);
sm.setOnline(true);

// 1. idle / auto 模式
assert.strictEqual(sm.getMotionMode(), "auto");
assert.strictEqual(sm.getSnapshot().state, "idle");
assert.strictEqual(sm.getSnapshot().fallback, "webm");

// 2. single-complete：单次点播期间不被重复 idle 或情绪同步打断，播完后完整回归 idle + auto
const dOnce = sm.playClipById("emotion_happy_01", { loop: false });
assert.strictEqual(dOnce.motionMode, "manual_once");
assert.strictEqual(dOnce.loop, false);
assert.strictEqual(dOnce.clip.id, "emotion_happy_01");

sm.setVoiceState("idle");
sm.setEmotion("calm");
sm.triggerClick();
assert.strictEqual(sm.getMotionMode(), "manual_once", "duplicate idle/emotion/click must not cut short single clip");
assert.strictEqual(sm.getSnapshot().clip.id, "emotion_happy_01");

const dDone = sm.onClipEnded("emotion_happy_01");
assert.strictEqual(dDone.motionMode, "auto");
assert.strictEqual(dDone.manual, false);
assert.strictEqual(dDone.state, "idle");
assert.strictEqual(dDone.fallback, "webm");

// 3. loop：手动循环锁定，不启动 timer，不被空闲情绪/点击打断；切换为单次后播完回归 auto
timers.clear();
const dLoop = sm.playClipById("emotion_shy_01", { loop: true });
assert.strictEqual(dLoop.motionMode, "manual_loop");
assert.strictEqual(dLoop.loop, true);
assert.strictEqual(timers.size, 0);

sm.setEmotion("happy");
sm.setVoiceState("idle");
sm.triggerClick();
assert.strictEqual(sm.getMotionMode(), "manual_loop");
assert.strictEqual(sm.getSnapshot().clip.id, "emotion_shy_01");

const dSwitchOnce = sm.setManualLoop(false);
assert.strictEqual(dSwitchOnce.motionMode, "manual_once");
assert.strictEqual(dSwitchOnce.loop, false);
assert.strictEqual(timers.size, 1);

const dLoopEnded = sm.onClipEnded("emotion_shy_01");
assert.strictEqual(dLoopEnded.motionMode, "auto");
assert.strictEqual(dLoopEnded.state, "idle");

// 4. off：关闭动作后零 timer，任何事件（语音/情绪/离线/上线/拖拽/点击）均保持静态 PNG
const dOff = sm.setMotionDisabled(true);
assert.strictEqual(dOff.motionMode, "off");
assert.strictEqual(dOff.fallback, "png");
assert.strictEqual(dOff.clip, null);
assert.strictEqual(timers.size, 0);

sm.setVoiceState("listening");
sm.setVoiceState("speaking");
sm.setSpeakingLevel(0.8);
sm.setVoiceState("idle");
sm.setEmotion("excited");
sm.setDragging(true);
sm.setDragging(false);
sm.setOnline(false);
sm.setOnline(true);
sm.triggerClick();
assert.strictEqual(sm.getMotionMode(), "off");
assert.strictEqual(sm.getSnapshot().fallback, "png");
assert.strictEqual(sm.getSnapshot().clip, null);
assert.strictEqual(timers.size, 0);

// 5. off -> auto 恢复自动轮播
const dBackAuto = sm.clearManualClip();
assert.strictEqual(dBackAuto.motionMode, "auto");
assert.strictEqual(dBackAuto.motionDisabled, false);
assert.strictEqual(dBackAuto.fallback, "webm");
assert.ok(dBackAuto.clip && dBackAuto.clip.id);

sm.destroy();
console.log("JS_FIVE_MODES_OK");
"""
        env = dict(os.environ, PET_WEB_DIR=WEB_DIR)
        proc = subprocess.run([node, "-e", js_script], capture_output=True, text=True, timeout=10, env=env)
        self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertIn("JS_FIVE_MODES_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
