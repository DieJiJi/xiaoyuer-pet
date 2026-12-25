# shell_ws.py
"""
小鱼儿桌宠 包3 <-> 包2 本地通信模块。

职责：
1. ShellWSServer：面向桌宠壳（Electron / 平板浏览器）的本地只读状态广播 WebSocket 服务。
   协议（UTF-8 JSON 帧）：
   - 连接初始快照（Server -> Client）：
     {"type": "hello", "protocol": 1, "state": "idle", "emotion": "calm", "level": 0.0, "ts": 1700000000000}
   - 状态变更（Server -> Client）：
     {"type": "state", "state": "idle" | "listening" | "thinking" | "speaking"}
   - 情绪变更（Server -> Client）：
     {"type": "emotion", "emotion": "happy" | "sleepy" | "calm" | "excited" | "sad"}
   - 说话音量电平（Server -> Client）：
     {"type": "level", "level": 0.0 ~ 1.0}
   - 麦克风暂停状态（双向）：
     Client -> Server: {"type": "mic", "paused": true | false}
     Server -> Client: {"type": "mic", "paused": true | false}
   - 心跳保活（双向）：
     Client -> Server: {"type": "ping"}  ==>  Server -> Client: {"type": "pong", "ts": ...}

   安全边界：本协议仅向壳广播状态/情绪/音量，并接受轻量心跳与麦克风暂停开关，不接收任何执行命令或开软件指令。

2. ShellWebServer（可选）：面向同一局域网平板浏览器的只读静态资源 HTTP 服务，
   严格锁定在 shell/web 目录内，不暴露项目根目录的 config.json 或 Python 源码。
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import hmac
import http.server
import inspect
import json
import logging
import math
import mimetypes
import os
import secrets
import threading
import time
import urllib.parse
from collections.abc import Callable
from typing import Any, Optional

import websockets
from websockets.exceptions import ConnectionClosed

log = logging.getLogger("shell_ws")

PROTOCOL_VERSION = 1
EMOTIONS = frozenset({"happy", "sleepy", "calm", "excited", "sad", "shy"})
DEFAULT_EMOTION = "calm"

STATES = frozenset({"idle", "listening", "thinking", "speaking"})
DEFAULT_STATE = "idle"

MODES = frozenset({"local", "cloud", "deepseek"})
DEFAULT_MODE = "local"

MAX_WS_FRAME_BYTES = 16 * 1024  # 客户端仅允许发送轻量 ping 帧


def normalize_mode(mode: Any) -> str:
    if isinstance(mode, str):
        val = mode.strip().lower()
        if val in MODES:
            return val
    return DEFAULT_MODE


def normalize_emotion(emotion: Any) -> str:
    if isinstance(emotion, str):
        val = emotion.strip().lower()
        if val in EMOTIONS:
            return val
    return DEFAULT_EMOTION


def normalize_state(state: Any) -> str:
    if isinstance(state, str):
        val = state.strip().lower()
        if val in STATES:
            return val
    return DEFAULT_STATE


def clamp_level(level: Any) -> float:
    try:
        val = float(level)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(val):
        return 0.0
    return round(max(0.0, min(1.0, val)), 3)


class ShellWSServer:
    """本地桌宠壳 WebSocket 广播服务（支持从音频播放线程安全推送音量电平）。"""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 18766,
        on_mic_pause: Optional[Callable[[bool], Any]] = None,
    ) -> None:
        self.host = host
        self._requested_port = int(port)
        self._bound_port: Optional[int] = None
        self._server: Any = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._clients: set[Any] = set()

        self._state: str = DEFAULT_STATE
        self._emotion: str = DEFAULT_EMOTION
        self._level: float = 0.0
        self._mic_paused: bool = False
        self._mode: str = DEFAULT_MODE
        self._on_mic_pause: Optional[Callable[[bool], Any]] = on_mic_pause
        self._on_mode_change: Optional[Callable[[str], Any]] = None
        self._last_sent_zero: bool = True
        self._skills: list[dict[str, Any]] = []
        self._on_skill_run: Optional[Callable[[str, dict[str, Any]], Any]] = None
        self._on_stop_speech: Optional[Callable[[str], Any]] = None
        self._pending_confirms: dict[str, tuple[str, asyncio.Future[tuple[bool, str, bool]]]] = {}
        self._on_confirm_requested: Optional[Callable[[dict[str, Any]], Any]] = None

    def set_stop_speech_handler(self, handler: Optional[Callable[[str], Any]]) -> None:
        self._on_stop_speech = handler

    def set_confirm_requested_handler(self, handler: Optional[Callable[[dict[str, Any]], Any]]) -> None:
        self._on_confirm_requested = handler

    def has_pending_confirm(self) -> bool:
        return any(not fut.done() for _nonce, fut in self._pending_confirms.values())

    def resolve_pending_confirm(
        self,
        approved: bool,
        *,
        source: str = "voice",
        remember: bool = False,
    ) -> bool:
        """从本地语音通道批准或拒绝当前最新待确认的敏感技能，并通知前端关闭弹窗。"""
        items = list(self._pending_confirms.items())
        for call_id, (_nonce, fut) in reversed(items):
            if not fut.done():
                status = "ok" if approved else "denied_by_user"
                fut.set_result((bool(approved), status, bool(approved and remember)))
                self._schedule(
                    self._broadcast,
                    {
                        "type": "skill_confirm_closed",
                        "call_id": call_id,
                        "approved": bool(approved),
                        "remember": bool(approved and remember),
                        "source": source,
                    },
                )
                return True
        return False

    def set_mic_pause_handler(self, handler: Optional[Callable[[bool], Any]]) -> None:
        self._on_mic_pause = handler

    def set_mode_change_handler(self, handler: Optional[Callable[[str], Any]]) -> None:
        self._on_mode_change = handler

    def set_skill_run_handler(self, handler: Optional[Callable[[str, dict[str, Any]], Any]]) -> None:
        self._on_skill_run = handler

    def set_skills(self, skills: list[dict[str, Any]]) -> None:
        self._skills = [dict(s) for s in skills if isinstance(s, dict)]
        self._schedule(self._apply_skills, list(self._skills))

    @property
    def mic_paused(self) -> bool:
        return self._mic_paused

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def port(self) -> int:
        return self._bound_port if self._bound_port is not None else self._requested_port

    @property
    def client_count(self) -> int:
        return len(self._clients)

    @property
    def snapshot(self) -> dict[str, Any]:
        return {
            "type": "hello",
            "protocol": PROTOCOL_VERSION,
            "state": self._state,
            "emotion": self._emotion,
            "level": self._level,
            "mic_paused": self._mic_paused,
            "mode": self._mode,
            "skills": list(self._skills),
            "ts": int(time.time() * 1000),
        }

    async def start(self) -> "ShellWSServer":
        if self._server is not None:
            return self
        self._loop = asyncio.get_running_loop()
        self._server = await websockets.serve(
            self._handle_client,
            self.host,
            self._requested_port,
            ping_interval=20.0,
            ping_timeout=60.0,
            max_size=MAX_WS_FRAME_BYTES,
        )
        sockets = getattr(self._server, "sockets", None) or []
        if sockets:
            self._bound_port = sockets[0].getsockname()[1]
        else:
            self._bound_port = self._requested_port
        log.info("shell ws listening on ws://%s:%d", self.host, self.port)
        return self

    async def stop(self) -> None:
        srv, self._server = self._server, None
        for _cid, (_nonce, fut) in list(self._pending_confirms.items()):
            if not fut.done():
                fut.set_result((False, "denied_timeout", False))
        self._pending_confirms.clear()
        clients = list(self._clients)
        self._clients.clear()
        for ws in clients:
            with contextlib.suppress(Exception):
                await ws.close(code=1001, reason="server shutting down")
        if srv is not None:
            srv.close()
            await srv.wait_closed()
        self._loop = None
        log.info("shell ws stopped")

    # ---------------- 线程安全发布接口 ----------------

    def publish_state(self, state: str) -> None:
        norm = normalize_state(state)
        self._schedule(self._apply_state, norm)

    def publish_emotion(self, emotion: str) -> None:
        norm = normalize_emotion(emotion)
        self._schedule(self._apply_emotion, norm)

    def publish_level(self, level: float) -> None:
        clamped = clamp_level(level)
        self._schedule(self._apply_level, clamped)

    def publish_mic_paused(self, paused: bool) -> None:
        self._schedule(self._apply_mic_paused, bool(paused))

    def publish_mode(self, mode: str) -> None:
        self._schedule(self._apply_mode, normalize_mode(mode))

    def publish_bubble(self, text: str, *, kind: str = "chat", is_error: bool = False) -> None:
        msg = str(text or "").strip()
        if not msg:
            return
        self._schedule(
            self._broadcast,
            {
                "type": "bubble",
                "text": msg,
                "kind": str(kind or "chat"),
                "is_error": bool(is_error),
            },
        )

    def publish_motion(self, clip_id: Optional[str] = None, state: Optional[str] = None) -> None:
        payload: dict[str, Any] = {"type": "motion"}
        if isinstance(clip_id, str) and clip_id.strip():
            payload["clip_id"] = clip_id.strip()
        if isinstance(state, str) and state.strip():
            payload["state"] = state.strip().lower()
        if len(payload) > 1:
            self._schedule(self._broadcast, payload)

    def publish_skill_result(self, result: dict[str, Any]) -> None:
        if not isinstance(result, dict):
            return
        payload = {
            "type": "skill_result",
            "call_id": str(result.get("call_id") or ""),
            "skill_id": str(result.get("skill_id") or ""),
            "skill_name": str(result.get("skill_name") or ""),
            "tier": str(result.get("tier") or ""),
            "ok": bool(result.get("ok", False)),
            "status": str(result.get("status") or ""),
            "message": str(result.get("message") or ""),
        }
        self._schedule(self._broadcast, payload)

    async def request_skill_confirm(self, req: dict[str, Any]) -> tuple[bool, str, bool]:
        """向本地桌宠壳发起敏感技能确认握手；无壳在线或超时一律拒绝。"""
        if not self._clients:
            return False, "denied_no_shell", False
        call_id = str(req.get("call_id") or secrets.token_hex(8))
        nonce = secrets.token_urlsafe(16)
        expires_ms = max(1000, int(req.get("expires_in_ms") or 15000))
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[tuple[bool, str, bool]] = loop.create_future()
        self._pending_confirms[call_id] = (nonce, fut)
        payload = {
            "type": "skill_confirm_request",
            "call_id": call_id,
            "nonce": nonce,
            "skill_id": str(req.get("skill_id") or ""),
            "skill_name": str(req.get("skill_name") or ""),
            "tier": str(req.get("tier") or "sensitive"),
            "source": str(req.get("source") or ""),
            "can_remember": bool(req.get("can_remember", False)),
            "target_app": str(req.get("target_app") or ""),
            "summary": str(req.get("summary") or ""),
            "reason": str(req.get("reason") or ""),
            "expires_in_ms": expires_ms,
        }
        try:
            if self._on_confirm_requested is not None:
                try:
                    cb_res = self._on_confirm_requested(payload)
                    if inspect.isawaitable(cb_res):
                        asyncio.create_task(cb_res)
                except Exception:
                    log.exception("confirm requested handler error")
            await self._broadcast(payload)
            return await asyncio.wait_for(fut, timeout=expires_ms / 1000.0)
        except asyncio.TimeoutError:
            self._schedule(
                self._broadcast,
                {
                    "type": "skill_confirm_closed",
                    "call_id": call_id,
                    "approved": False,
                    "remember": False,
                    "source": "timeout",
                },
            )
            return False, "denied_timeout", False
        finally:
            self._pending_confirms.pop(call_id, None)

    def _schedule(self, fn: Any, arg: Any) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            # 服务尚未启动时仅更新本地快照
            if fn == self._apply_state:
                self._state = arg
            elif fn == self._apply_emotion:
                self._emotion = arg
            elif fn == self._apply_level:
                self._level = arg
            elif fn == self._apply_mic_paused:
                self._mic_paused = arg
            elif fn == self._apply_mode:
                self._mode = arg
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            loop.create_task(fn(arg))
        else:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(lambda: loop.create_task(fn(arg)))

    async def _apply_state(self, state: str) -> None:
        if state == self._state:
            return
        self._state = state
        await self._broadcast({"type": "state", "state": state})
        if state != "speaking" and self._level > 0.0:
            self._level = 0.0
            self._last_sent_zero = True
            await self._broadcast({"type": "level", "level": 0.0})

    async def _apply_emotion(self, emotion: str) -> None:
        self._emotion = emotion
        await self._broadcast({"type": "emotion", "emotion": emotion})

    async def _apply_level(self, level: float) -> None:
        self._level = level
        if level > 0.0:
            self._last_sent_zero = False
            if self._state != "speaking":
                self._state = "speaking"
                await self._broadcast({"type": "state", "state": "speaking"})
            await self._broadcast({"type": "level", "level": level})
        else:
            if not self._last_sent_zero:
                self._last_sent_zero = True
                await self._broadcast({"type": "level", "level": 0.0})

    async def _apply_mic_paused(self, paused: bool) -> None:
        paused = bool(paused)
        if paused == self._mic_paused:
            return
        self._mic_paused = paused
        await self._broadcast({"type": "mic", "paused": self._mic_paused})

    async def _apply_mode(self, mode: str) -> None:
        norm = normalize_mode(mode)
        if norm == self._mode:
            return
        self._mode = norm
        await self._broadcast({"type": "mode", "mode": self._mode})

    async def _apply_skills(self, skills: list[dict[str, Any]]) -> None:
        await self._broadcast({"type": "skills", "skills": skills})

    async def _broadcast(self, payload: dict[str, Any]) -> None:
        if not self._clients:
            return
        raw = json.dumps(payload, ensure_ascii=False)
        dead: list[Any] = []
        for ws in list(self._clients):
            try:
                await ws.send(raw)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self._clients.discard(ws)

    async def _handle_client(self, ws: Any, *_args: Any) -> None:
        self._clients.add(ws)
        remote = getattr(ws, "remote_address", None)
        log.info("shell client connected remote=%r total=%d", remote, len(self._clients))
        try:
            await ws.send(json.dumps(self.snapshot, ensure_ascii=False))
            async for raw in ws:
                if isinstance(raw, bytes):
                    continue
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                msg_type = msg.get("type")
                if msg_type == "ping":
                    await ws.send(json.dumps({"type": "pong", "ts": int(time.time() * 1000)}))
                elif msg_type == "mic" and isinstance(msg.get("paused"), bool):
                    paused = msg["paused"]
                    if self._on_mic_pause is not None:
                        try:
                            res = self._on_mic_pause(paused)
                            if isinstance(res, bool):
                                paused = res
                        except Exception:
                            log.exception("mic pause handler error")
                    if paused != self._mic_paused:
                        await self._apply_mic_paused(paused)
                    else:
                        await ws.send(json.dumps({"type": "mic", "paused": self._mic_paused}))
                elif msg_type == "mode" and isinstance(msg.get("mode"), str):
                    target_mode = normalize_mode(msg["mode"])
                    if self._on_mode_change is not None:
                        try:
                            res = self._on_mode_change(target_mode)
                            if isinstance(res, str):
                                target_mode = normalize_mode(res)
                        except Exception:
                            log.exception("mode change handler error")
                    if target_mode != self._mode:
                        await self._apply_mode(target_mode)
                    else:
                        await ws.send(json.dumps({"type": "mode", "mode": self._mode}))
                elif msg_type == "skill_confirm_reply":
                    call_id = msg.get("call_id")
                    nonce = msg.get("nonce")
                    approved = msg.get("approved")
                    remember = bool(msg.get("remember", False))
                    if (
                        isinstance(call_id, str)
                        and isinstance(nonce, str)
                        and isinstance(approved, bool)
                    ):
                        pending = self._pending_confirms.get(call_id)
                        if pending is not None:
                            expected_nonce, fut = pending
                            if not fut.done() and hmac.compare_digest(nonce, expected_nonce):
                                fut.set_result((approved, "ok" if approved else "denied_by_user", bool(approved and remember)))
                elif msg_type in ("stop_speech", "interrupt"):
                    src = str(msg.get("source") or "ui")
                    if self._on_stop_speech is not None:
                        try:
                            res = self._on_stop_speech(src)
                            if inspect.isawaitable(res):
                                asyncio.create_task(res)
                        except Exception:
                            log.exception("stop_speech handler error")
                    await self._broadcast({"type": "speech_stopped", "source": src})
                elif msg_type == "skill_run":
                    skill_id = msg.get("skill_id")
                    raw_args = msg.get("args")
                    if (
                        isinstance(skill_id, str)
                        and skill_id.strip()
                        and (raw_args is None or isinstance(raw_args, dict))
                        and self._on_skill_run is not None
                    ):
                        try:
                            res = self._on_skill_run(skill_id.strip(), dict(raw_args or {}))
                            if inspect.isawaitable(res):
                                asyncio.create_task(res)
                        except Exception:
                            log.exception("skill_run handler error")
        except ConnectionClosed:
            pass
        except Exception:
            log.exception("shell client handler error")
        finally:
            self._clients.discard(ws)
            log.info("shell client disconnected remote=%r total=%d", remote, len(self._clients))


# =====================================================================
# 可选只读静态页面服务（供平板浏览器全屏访问 shell/web/index.html）
# =====================================================================

_ALLOWED_STATIC_EXTS = frozenset({
    ".html", ".css", ".js", ".mjs", ".json",
    ".png", ".jpg", ".jpeg", ".webp", ".svg", ".ico", ".webm",
    # 包4 Live2D 静态资源扩展名预留
    ".moc3", ".wasm", ".mp3", ".wav",
})

_EXTRA_MIME = {
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".wasm": "application/wasm",
    ".webm": "video/webm",
}


class ShellWebServer:
    """严格锁定在 shell/web 目录内的只读 HTTP 服务（禁止目录列表与路径穿越）。"""

    def __init__(self, web_root: str, host: str = "127.0.0.1", port: int = 18767) -> None:
        self.web_root = os.path.realpath(web_root)
        self.host = host
        self._requested_port = int(port)
        self._httpd: Optional[http.server.ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def port(self) -> int:
        if self._httpd is not None:
            return int(self._httpd.server_address[1])
        return self._requested_port

    def start(self) -> "ShellWebServer":
        if self._httpd is not None:
            return self
        if not os.path.isdir(self.web_root):
            raise FileNotFoundError(f"shell web directory not found: {self.web_root}")

        root = self.web_root

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self._serve(head_only=False)

            def do_HEAD(self) -> None:
                self._serve(head_only=True)

            def _serve(self, *, head_only: bool) -> None:
                parsed = urllib.parse.urlsplit(self.path)
                rel = urllib.parse.unquote(parsed.path or "/")
                if rel in ("", "/"):
                    rel = "/index.html"
                candidate = os.path.realpath(os.path.join(root, rel.lstrip("/\\")))
                # 严格防穿越：目标必须在 root 目录下
                try:
                    common = os.path.commonpath([root, candidate])
                except ValueError:
                    common = ""
                if common != root or not os.path.isfile(candidate):
                    self._send_text(404, "Not Found")
                    return
                _, ext = os.path.splitext(candidate)
                ext = ext.lower()
                if ext not in _ALLOWED_STATIC_EXTS:
                    self._send_text(403, "Forbidden")
                    return
                try:
                    with open(candidate, "rb") as f:
                        data = f.read()
                except OSError:
                    self._send_text(500, "Internal Server Error")
                    return
                ctype = _EXTRA_MIME.get(ext) or mimetypes.guess_type(candidate)[0] or "application/octet-stream"
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-cache")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                if not head_only:
                    self.wfile.write(data)

            def _send_text(self, status: int, text: str) -> None:
                raw = text.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, fmt: str, *args: Any) -> None:
                log.debug("shell http: " + fmt, *args)

        self._httpd = http.server.ThreadingHTTPServer((self.host, self._requested_port), Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="shell-web-http", daemon=True)
        self._thread.start()
        log.info("shell web page serving at http://%s:%d/ (root=%s)", self.host, self.port, self.web_root)
        return self

    def stop(self) -> None:
        httpd, self._httpd = self._httpd, None
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        log.info("shell web server stopped")


# =====================================================================
# 本地离线演示入口（无需云端桥/麦克风/TTS，仅在本地循环推送情绪和模拟说话波形）
# =====================================================================

async def _run_local_demo(host: str, ws_port: int, serve_web: bool, web_port: int) -> None:
    here = os.path.dirname(os.path.abspath(__file__))
    web_root = os.path.join(here, "shell", "web")
    ws_srv = await ShellWSServer(host=host, port=ws_port).start()
    web_srv: Optional[ShellWebServer] = None
    if serve_web and os.path.isdir(web_root):
        web_srv = ShellWebServer(web_root=web_root, host=host, port=web_port).start()
    emotions = ["calm", "happy", "excited", "sleepy", "sad"]
    idx = 0
    try:
        while True:
            emo = emotions[idx % len(emotions)]
            idx += 1
            ws_srv.publish_emotion(emo)
            ws_srv.publish_state("listening")
            await asyncio.sleep(1.0)
            ws_srv.publish_state("thinking")
            await asyncio.sleep(0.8)
            ws_srv.publish_state("speaking")
            for step in range(45):
                # 生成自然的音节起伏包络
                syllable = abs(math.sin(step * 0.48)) * (0.55 + 0.45 * math.sin(step * 0.17))
                ws_srv.publish_level(syllable if step % 9 != 8 else 0.02)
                await asyncio.sleep(0.05)
            ws_srv.publish_level(0.0)
            ws_srv.publish_state("idle")
            await asyncio.sleep(1.8)
    finally:
        if web_srv is not None:
            web_srv.stop()
        await ws_srv.stop()


def main(argv: Optional[list[str]] = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser(description="小鱼儿桌宠本地壳 WebSocket 服务（独立离线演示模式）")
    p.add_argument("--host", default="127.0.0.1", help="监听地址（本机 127.0.0.1，局域网平板访问填 0.0.0.0）")
    p.add_argument("--port", type=int, default=18766, help="WebSocket 端口（默认 18766）")
    p.add_argument("--serve-web", action="store_true", help="同时启动 shell/web 静态页面 HTTP 服务")
    p.add_argument("--web-port", type=int, default=18767, help="静态页面 HTTP 端口（默认 18767）")
    args = p.parse_args(argv)
    try:
        asyncio.run(_run_local_demo(args.host, args.port, args.serve_web, args.web_port))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
