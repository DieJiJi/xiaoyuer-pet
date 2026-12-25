# bridge_server.py
"""
AstrBot 插件对接桥 —— WebSocket 协议定义 + 服务器实现

入站（客户端 -> 服务器）:
  {"type": "chat", "text": str, "session_id": str}
  {"type": "pong"}            # 回应服务器心跳
  {"type": "ping"}            # 可选，服务器回 pong

出站（服务器 -> 客户端）:
  {"type": "delta", "text": str} × N    # 流式回复片段
  {"type": "done", "emotion": str, "action": null | {"type": "open_app", "name": str}}
  {"type": "error", "code": str, "message": str}   # 协议扩展
  {"type": "ping", "ts": int}          # 应用层心跳

鉴权（启用 auth_token 时强制校验）:
  1. HTTP Header: Authorization: Bearer <token>
  2. HTTP Header: X-Bridge-Token: <token>
  3. URL Query:   ws://host:port/?token=<token>

emotion 取值: happy / sleepy / calm / excited / sad，非法值回退 calm。
"""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import os
import time
import urllib.parse
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any, Optional, Union

import websockets
from websockets.exceptions import ConnectionClosed

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("bridge")

# ---------- 协议常量 ----------

EMOTIONS = frozenset({"happy", "sleepy", "calm", "excited", "sad"})
DEFAULT_EMOTION = "calm"
ACTION_TYPE_OPEN_APP = "open_app"

HEARTBEAT_INTERVAL = 15.0  # 服务器主动 ping 周期（秒）
HEARTBEAT_TIMEOUT = 45.0   # 超过该时间未收到 pong 判定断线
MAX_FRAME_BYTES = 1 << 20
WS_CLOSE_UNAUTHORIZED = 4401


class ProtocolError(Exception):
    """入站消息不符合协议。"""


# ---------- 消息模型 ----------

@dataclass(slots=True)
class Action:
    type: str
    name: str

    def to_dict(self) -> dict[str, str]:
        return {"type": self.type, "name": self.name}


@dataclass(slots=True)
class Delta:
    text: str


@dataclass(slots=True)
class Done:
    emotion: str = DEFAULT_EMOTION
    action: Optional[Action] = None
    skill: Optional[dict[str, Any]] = None


ReplyEvent = Union[Delta, Done, dict[str, Any]]
ReplyHandler = Callable[[str, str], AsyncIterator[ReplyEvent]]


# ---------- 协议编解码 ----------

def parse_inbound(raw: Union[str, bytes]) -> dict[str, str]:
    if isinstance(raw, bytes):
        raise ProtocolError("binary frames are not supported")
    try:
        msg = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ProtocolError(f"invalid json: {exc.msg}") from exc
    if not isinstance(msg, dict):
        raise ProtocolError("message must be a JSON object")

    mtype = msg.get("type")
    if mtype in ("ping", "pong"):
        return {"type": mtype}
    if mtype != "chat":
        raise ProtocolError(f"unknown message type: {mtype!r}")

    text = msg.get("text")
    session_id = msg.get("session_id")
    if not isinstance(text, str) or not text.strip():
        raise ProtocolError("chat.text must be a non-empty string")
    if not isinstance(session_id, str) or not session_id.strip():
        raise ProtocolError("chat.session_id must be a non-empty string")
    return {"type": "chat", "text": text, "session_id": session_id}


def build_done(emotion: Any, action: Any, skill: Any = None) -> dict[str, Any]:
    """校验并构造 done 帧；非法 emotion/action/skill 降级而非中断会话。"""
    if emotion not in EMOTIONS:
        log.warning("invalid emotion %r, fallback to %s", emotion, DEFAULT_EMOTION)
        emotion = DEFAULT_EMOTION

    act: Optional[dict[str, Any]] = None
    if isinstance(action, Action):
        act = action.to_dict()
    elif isinstance(action, dict):
        act = action
    if act is not None:
        name = act.get("name")
        if (
            act.get("type") != ACTION_TYPE_OPEN_APP
            or not isinstance(name, str)
            or not name.strip()
        ):
            log.warning("invalid action %r, dropped", act)
            act = None
        else:
            act = {"type": ACTION_TYPE_OPEN_APP, "name": name}

    payload: dict[str, Any] = {"type": "done", "emotion": emotion, "action": act}
    if skill is not None:
        if isinstance(skill, dict):
            sid = skill.get("skill_id") or skill.get("skill") or skill.get("id")
            sargs = skill.get("args")
            if isinstance(sid, str) and sid.strip() and (sargs is None or isinstance(sargs, dict)):
                norm_skill: dict[str, Any] = {"skill_id": sid.strip(), "args": dict(sargs or {})}
                if isinstance(skill.get("reason"), str) and skill["reason"].strip():
                    norm_skill["reason"] = skill["reason"].strip()
                payload["skill"] = norm_skill
            else:
                log.warning("invalid skill %r, dropped", skill)
        else:
            log.warning("invalid skill %r, dropped", skill)

    return payload


# ---------- Token 鉴权 ----------

def extract_ws_token(ws: Any) -> str:
    """从 WebSocket 握手请求头或 URL Query 中提取鉴权 token（兼容 websockets v10~v17+）。"""
    req = getattr(ws, "request", None)
    headers = getattr(req, "headers", None) if req is not None else getattr(ws, "request_headers", None)
    path = getattr(req, "path", None) if req is not None else getattr(ws, "path", "")

    if headers is not None:
        auth_val = headers.get("Authorization") or headers.get("authorization") or ""
        if isinstance(auth_val, str) and auth_val.lower().startswith("bearer "):
            token = auth_val[7:].strip()
            if token:
                return token
        x_token = headers.get("X-Bridge-Token") or headers.get("x-bridge-token") or ""
        if isinstance(x_token, str) and x_token.strip():
            return x_token.strip()

    if isinstance(path, str) and "?" in path:
        query = urllib.parse.urlsplit(path).query
        params = urllib.parse.parse_qs(query)
        q_tokens = params.get("token")
        if q_tokens and q_tokens[0].strip():
            return q_tokens[0].strip()

    return ""


def verify_ws_token(ws: Any, expected_token: Optional[str]) -> bool:
    """常量时间比对 token；expected_token 为空时表示未开启鉴权。"""
    if not expected_token:
        return True
    actual = extract_ws_token(ws)
    if not actual:
        return False
    return hmac.compare_digest(actual.encode("utf-8"), expected_token.encode("utf-8"))


# ---------- 占位回复生成 ----------

async def generate_reply(text: str, session_id: str) -> AsyncIterator[ReplyEvent]:
    """占位实现：接入 AstrBot 时替换为 AstrBotReplyBridge.generate_reply。"""
    log.info("generate_reply session=%s text=%r", session_id, text[:64])
    for piece in ("好的，", "我收到了：", text):
        await asyncio.sleep(0.05)
        yield Delta(piece)
    yield Done(emotion="calm", action=None)


# ---------- 连接管理 ----------

@dataclass
class Connection:
    id: str
    ws: Any
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    chat_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    sessions: set[str] = field(default_factory=set)
    last_pong: float = field(default_factory=time.monotonic)
    alive: bool = True

    async def send(self, payload: dict[str, Any]) -> None:
        """串行化写帧，避免并发 send 交错。"""
        async with self.lock:
            await self.ws.send(json.dumps(payload, ensure_ascii=False))

    async def close(self, reason: str = "", code: int = 1000) -> None:
        self.alive = False
        with contextlib.suppress(Exception):
            await self.ws.close(code=code, reason=reason[:120])


class ConnectionManager:
    def __init__(self) -> None:
        self._conns: dict[str, Connection] = {}

    def add(self, ws: Any) -> Connection:
        conn = Connection(id=uuid.uuid4().hex, ws=ws)
        self._conns[conn.id] = conn
        log.info("connected conn=%s total=%d", conn.id, len(self._conns))
        return conn

    def remove(self, conn_id: str) -> None:
        self._conns.pop(conn_id, None)
        log.info("disconnected conn=%s total=%d", conn_id, len(self._conns))

    def get(self, conn_id: str) -> Optional[Connection]:
        return self._conns.get(conn_id)

    @property
    def count(self) -> int:
        return len(self._conns)

    async def close_all(self, reason: str = "server shutdown") -> None:
        await asyncio.gather(
            *(c.close(reason) for c in list(self._conns.values())),
            return_exceptions=True,
        )


manager = ConnectionManager()


# ---------- 心跳 ----------

async def heartbeat_loop(
    conn: Connection,
    interval: float = HEARTBEAT_INTERVAL,
    timeout: float = HEARTBEAT_TIMEOUT,
) -> None:
    try:
        while conn.alive:
            await asyncio.sleep(interval)
            if not conn.alive:
                break
            if time.monotonic() - conn.last_pong > timeout:
                log.warning("heartbeat timeout conn=%s", conn.id)
                await conn.close("heartbeat timeout")
                break
            try:
                await conn.send({"type": "ping", "ts": int(time.time() * 1000)})
            except ConnectionClosed:
                break
            except Exception:
                log.exception("heartbeat send failed conn=%s", conn.id)
                break
    except asyncio.CancelledError:
        raise


# ---------- 业务处理 ----------

async def handle_chat(
    conn: Connection,
    text: str,
    session_id: str,
    reply_handler: Optional[ReplyHandler] = None,
) -> None:
    conn.sessions.add(session_id)
    emotion: Any = DEFAULT_EMOTION
    action: Any = None
    skill: Any = None
    handler = reply_handler or generate_reply

    try:
        # 同连接内串行，保证流式 delta 不交错
        async with conn.chat_lock:
            async for ev in handler(text, session_id):
                if isinstance(ev, Delta):
                    if ev.text:
                        await conn.send({"type": "delta", "text": ev.text})
                elif isinstance(ev, Done):
                    emotion, action, skill = ev.emotion, ev.action, ev.skill
                elif isinstance(ev, dict):
                    ev_type = ev.get("type")
                    if ev_type == "delta":
                        piece = ev.get("text")
                        if isinstance(piece, str) and piece:
                            await conn.send({"type": "delta", "text": piece})
                    elif ev_type == "done":
                        emotion = ev.get("emotion", DEFAULT_EMOTION)
                        action = ev.get("action")
                        skill = ev.get("skill") or ev.get("skill_call")
    except (ConnectionClosed, asyncio.CancelledError):
        raise
    except Exception as exc:
        log.exception("generate_reply failed conn=%s session=%s", conn.id, session_id)
        with contextlib.suppress(ConnectionClosed):
            await conn.send({
                "type": "error",
                "code": "reply_failed",
                "message": f"{type(exc).__name__}: {exc}",
            })
        return

    await conn.send(build_done(emotion, action, skill=skill))


async def on_message(
    conn: Connection,
    raw: Union[str, bytes],
    reply_handler: Optional[ReplyHandler] = None,
) -> None:
    try:
        msg = parse_inbound(raw)
    except ProtocolError as exc:
        log.warning("protocol error conn=%s: %s", conn.id, exc)
        await conn.send({"type": "error", "code": "bad_request", "message": str(exc)})
        return

    mtype = msg["type"]
    if mtype == "ping":
        await conn.send({"type": "pong"})
    elif mtype == "pong":
        conn.last_pong = time.monotonic()
    elif mtype == "chat":
        await handle_chat(conn, msg["text"], msg["session_id"], reply_handler=reply_handler)


# ---------- 连接处理与服务器封装 ----------

async def handle_connection(
    ws: Any,
    *args: Any,
    conn_manager: Optional[ConnectionManager] = None,
    reply_handler: Optional[ReplyHandler] = None,
    auth_token: Optional[str] = None,
    heartbeat_interval: float = HEARTBEAT_INTERVAL,
    heartbeat_timeout: float = HEARTBEAT_TIMEOUT,
) -> None:
    if not verify_ws_token(ws, auth_token):
        log.warning("unauthorized connection rejected remote=%r", getattr(ws, "remote_address", None))
        with contextlib.suppress(Exception):
            await ws.send(json.dumps({
                "type": "error",
                "code": "unauthorized",
                "message": "invalid or missing auth token",
            }, ensure_ascii=False))
        with contextlib.suppress(Exception):
            await ws.close(code=WS_CLOSE_UNAUTHORIZED, reason="unauthorized")
        return

    mgr = conn_manager or manager
    conn = mgr.add(ws)
    hb_task = asyncio.create_task(
        heartbeat_loop(conn, interval=heartbeat_interval, timeout=heartbeat_timeout)
    )

    try:
        async for raw in ws:
            try:
                await on_message(conn, raw, reply_handler=reply_handler)
            except ConnectionClosed:
                raise
            except Exception:
                log.exception("unhandled error conn=%s", conn.id)
                with contextlib.suppress(Exception):
                    await conn.send({
                        "type": "error",
                        "code": "internal",
                        "message": "internal server error",
                    })
    except ConnectionClosed:
        pass
    except Exception:
        log.exception("connection loop crashed conn=%s", conn.id)
    finally:
        conn.alive = False
        hb_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await hb_task
        mgr.remove(conn.id)
        await conn.close("bye")


class BridgeServer:
    """可嵌入 AstrBot 插件或独立运行的 WebSocket 对接桥服务器。"""

    def __init__(
        self,
        host: str = "0.0.0.0",
        port: int = 8765,
        generate_reply: Optional[ReplyHandler] = None,
        auth_token: Optional[str] = None,
        require_auth: bool = False,
        heartbeat_interval: float = HEARTBEAT_INTERVAL,
        heartbeat_timeout: float = HEARTBEAT_TIMEOUT,
    ) -> None:
        self.host = host
        self._requested_port = port
        self._bound_port: Optional[int] = None
        self._reply_handler = generate_reply
        env_token = os.environ.get("BRIDGE_AUTH_TOKEN", "").strip()
        resolved_token = auth_token.strip() if isinstance(auth_token, str) else env_token
        self.auth_token: Optional[str] = resolved_token or None
        self.require_auth = require_auth
        self.heartbeat_interval = heartbeat_interval
        self.heartbeat_timeout = heartbeat_timeout
        self.manager = ConnectionManager()
        self._server: Any = None

    @property
    def port(self) -> int:
        return self._bound_port if self._bound_port is not None else self._requested_port

    async def _on_connect(self, ws: Any, *args: Any) -> None:
        await handle_connection(
            ws,
            *args,
            conn_manager=self.manager,
            reply_handler=self._reply_handler,
            auth_token=self.auth_token,
            heartbeat_interval=self.heartbeat_interval,
            heartbeat_timeout=self.heartbeat_timeout,
        )

    async def start(self) -> "BridgeServer":
        if self._server is not None:
            return self
        if self.require_auth and not self.auth_token:
            raise ValueError("require_auth=True requires a non-empty auth_token")

        self._server = await websockets.serve(
            self._on_connect,
            self.host,
            self._requested_port,
            ping_interval=None,
            ping_timeout=None,
            max_size=MAX_FRAME_BYTES,
        )
        sockets = getattr(self._server, "sockets", None) or []
        if sockets:
            self._bound_port = sockets[0].getsockname()[1]
        else:
            self._bound_port = self._requested_port
        log.info(
            "bridge server listening on ws://%s:%d (auth=%s)",
            self.host,
            self.port,
            "enabled" if self.auth_token else "disabled",
        )
        return self

    async def stop(self) -> None:
        if self._server is None:
            return
        await self.manager.close_all("server shutdown")
        self._server.close()
        await self._server.wait_closed()
        self._server = None
        self._bound_port = None
        log.info("bridge server stopped")

    async def __aenter__(self) -> "BridgeServer":
        return await self.start()

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.stop()


async def amain(
    host: str = "0.0.0.0",
    port: int = 8765,
    auth_token: Optional[str] = None,
    reply_handler: Optional[ReplyHandler] = None,
) -> None:
    async with BridgeServer(
        host=host,
        port=port,
        generate_reply=reply_handler,
        auth_token=auth_token,
    ):
        await asyncio.Future()


if __name__ == "__main__":
    try:
        asyncio.run(amain())
    except KeyboardInterrupt:
        pass
