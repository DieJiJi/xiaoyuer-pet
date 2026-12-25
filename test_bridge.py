"""
包1 第三段本地整合验收测试（纯本地 Mock，不连接任何远程服务器）。

覆盖：
1. 启动 BridgeServer + 默认占位回复：客户端发送 {"type":"chat","text":"你好","session_id":"test"}，
   断言收到 delta 流与 done 帧，且 emotion 合法。
2. BridgeServer + AstrBotReplyBridge（本地 Mock AstrBot Context）端到端联动：
   验证流式切句、[[META:...]] 防泄漏剥离、Delta/Done 接口对齐、会话历史写回。
3. Token 鉴权校验：无/错 token 拒绝连接，Header Bearer 与 URL Query token 放行。
"""
from __future__ import annotations

import asyncio
import inspect
import json
import unittest
from dataclasses import dataclass
from typing import Any

import websockets
from websockets.exceptions import ConnectionClosed

from astrbot_reply import (
    _BRIDGE_PROTOCOL_PROMPT,
    AstrBotReplyBridge,
    ReplyBridgeConfig,
    parse_meta_full,
)
from bridge_server import EMOTIONS, BridgeServer, WS_CLOSE_UNAUTHORIZED


def _ws_connect(uri: str, headers: dict[str, str] | None = None) -> Any:
    """兼容 websockets v10~v17+ 的客户端连接辅助（直连本地，禁用系统代理干扰）。"""
    sig = inspect.signature(websockets.connect)
    kwargs: dict[str, Any] = {}
    if "proxy" in sig.parameters:
        kwargs["proxy"] = None
    if headers:
        if "additional_headers" in sig.parameters:
            kwargs["additional_headers"] = headers
        else:
            kwargs["extra_headers"] = headers
    return websockets.connect(uri, **kwargs)


async def _collect_reply_frames(ws: Any, timeout: float = 5.0) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """接收直到 done 或 error 帧，返回 (deltas, terminal_frame)。"""
    deltas: list[dict[str, Any]] = []
    while True:
        raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
        frame = json.loads(raw)
        ftype = frame.get("type")
        if ftype == "ping":
            await ws.send(json.dumps({"type": "pong"}))
            continue
        if ftype == "delta":
            deltas.append(frame)
        elif ftype in ("done", "error"):
            return deltas, frame


# ---------- 本地 Mock AstrBot 对象 ----------

@dataclass
class _MockChunk:
    completion_text: str
    is_chunk: bool = True


@dataclass
class _MockConversation:
    history: list[dict[str, str]]
    persona_id: str = "xiaoyuer"


class _MockConvManager:
    def __init__(self) -> None:
        self.saved: dict[tuple[str, str], list[dict[str, str]]] = {}

    async def get_curr_conversation_id(self, umo: str) -> str:
        return "cid-test-001"

    async def get_conversation(self, umo: str, cid: str) -> _MockConversation:
        hist = self.saved.get((umo, cid), [])
        return _MockConversation(history=list(hist))

    async def update_conversation(
        self,
        unified_msg_origin: str,
        conversation_id: str,
        history: list[dict[str, str]],
    ) -> None:
        self.saved[(unified_msg_origin, conversation_id)] = list(history)


class _MockPersonaManager:
    async def get_persona(self, persona_id: str) -> dict[str, str]:
        return {"prompt": "你是小鱼儿。"}


class _MockProvider:
    async def text_chat_stream(
        self,
        prompt: str,
        session_id: str,
        contexts: list[dict[str, Any]],
        system_prompt: str,
    ):
        pieces = [
            "你好呀！",
            "见到你真开心。",
            "[[META:",
            '{"emotion":"happy","open_app":"微信"}]]',
        ]
        for p in pieces:
            await asyncio.sleep(0.01)
            yield _MockChunk(completion_text=p, is_chunk=True)


class _MockAstrBotContext:
    def __init__(self) -> None:
        self.conversations = _MockConvManager()
        self.persona_manager = _MockPersonaManager()
        self._provider = _MockProvider()

    def get_using_provider(self, umo: str = "") -> _MockProvider:
        return self._provider


# ---------- 测试用例 ----------

class BridgeIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_placeholder_reply_chat(self) -> None:
        """要求2核心用例：启动桥、用占位回复、发 {type:chat,text:你好,session_id:test}，断言收到 delta 和 done 且 emotion 合法。"""
        async with BridgeServer(host="127.0.0.1", port=0) as server:
            uri = f"ws://127.0.0.1:{server.port}"
            async with _ws_connect(uri) as ws:
                await ws.send(
                    json.dumps(
                        {"type": "chat", "text": "你好", "session_id": "test"},
                        ensure_ascii=False,
                    )
                )
                deltas, done = await _collect_reply_frames(ws)

        self.assertGreaterEqual(len(deltas), 1, "应至少收到一条 delta 流式片段")
        merged_text = "".join(d["text"] for d in deltas)
        self.assertIn("你好", merged_text)
        self.assertEqual(done.get("type"), "done")
        self.assertIn(done.get("emotion"), EMOTIONS, f"非法 emotion: {done.get('emotion')!r}")
        self.assertIsNone(done.get("action"))

    async def test_astrbot_reply_bridge_integration(self) -> None:
        """验证 astrbot_reply.py 与 bridge_server.py 接口对齐及 [[META:...]] 防泄漏剥离。"""
        ctx = _MockAstrBotContext()
        reply_bridge = AstrBotReplyBridge(
            context=ctx,
            config=ReplyBridgeConfig(
                owner_qq="123456789",
                allowed_apps={"微信", "网易云音乐"},
            ),
        )

        async with BridgeServer(
            host="127.0.0.1",
            port=0,
            generate_reply=reply_bridge.generate_reply,
        ) as server:
            uri = f"ws://127.0.0.1:{server.port}"
            async with _ws_connect(uri) as ws:
                await ws.send(
                    json.dumps(
                        {"type": "chat", "text": "你好", "session_id": "test"},
                        ensure_ascii=False,
                    )
                )
                deltas, done = await _collect_reply_frames(ws)

        self.assertEqual([d["text"] for d in deltas], ["你好呀！", "见到你真开心。"])
        for d in deltas:
            self.assertNotIn("[[META", d["text"])

        self.assertEqual(done.get("type"), "done")
        self.assertIn(done.get("emotion"), EMOTIONS)
        self.assertEqual(done.get("emotion"), "happy")
        self.assertEqual(done.get("action"), {"type": "open_app", "name": "微信"})

        saved_hist = ctx.conversations.saved[("local_node:FriendMessage:test", "cid-test-001")]
        self.assertEqual(
            saved_hist,
            [
                {"role": "user", "content": "你好"},
                {"role": "assistant", "content": "你好呀！见到你真开心。"},
            ],
        )

    def test_meta_close_app_and_failure_honesty_protocol(self) -> None:
        """验证 META 支持 close_app / skill 解析，且协议提示词包含失败诚实性约束。"""
        clean, emo, act, skill = parse_meta_full(
            '好的，我来发起关闭豆包的请求，请在桌面上确认一下哦。\n[[META:{"emotion":"calm","close_app":"豆包"}]]'
        )
        self.assertEqual(clean, "好的，我来发起关闭豆包的请求，请在桌面上确认一下哦。")
        self.assertEqual(emo, "calm")
        self.assertIsNone(act)
        self.assertEqual(skill["skill_id"], "close_app")
        self.assertEqual(skill["args"], {"name": "豆包"})

        # 非法路径穿越/注入名称被拦截
        _c2, _e2, _a2, bad_skill = parse_meta_full(
            '尝试关闭。\n[[META:{"emotion":"calm","close_app":"../cmd.exe;whoami"}]]'
        )
        self.assertIsNone(bad_skill)

        # 协议提示词明确禁止在未确认前声称成功，且未经本地执行时必须说明无法确认
        self.assertIn("close_app", _BRIDGE_PROTOCOL_PROMPT)
        self.assertIn("失败诚实性", _BRIDGE_PROTOCOL_PROMPT)
        self.assertIn("已经关掉了", _BRIDGE_PROTOCOL_PROMPT)
        self.assertIn("无法确认", _BRIDGE_PROTOCOL_PROMPT)

        import os
        note_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "CLOUD-EMOTION-PROMPT-NOTE.md")
        with open(note_path, "r", encoding="utf-8") as f:
            note_text = f.read()
        self.assertIn("无法确认", note_text)
        self.assertIn("skill_result", note_text)

    async def test_token_auth_enforced(self) -> None:
        """验证启用 auth_token 时的拒绝与放行（Header Bearer / URL Query）。"""
        secret = "pet-bridge-token-2026"
        async with BridgeServer(
            host="127.0.0.1",
            port=0,
            auth_token=secret,
            require_auth=True,
        ) as server:
            base_uri = f"ws://127.0.0.1:{server.port}"

            # 1) 未带 token -> 收到 unauthorized 错误帧并以 4401 关闭
            async with _ws_connect(base_uri) as ws_unauth:
                raw_err = await asyncio.wait_for(ws_unauth.recv(), timeout=3.0)
                err_frame = json.loads(raw_err)
                self.assertEqual(err_frame.get("type"), "error")
                self.assertEqual(err_frame.get("code"), "unauthorized")
                with self.assertRaises(ConnectionClosed) as ctx_exc:
                    await asyncio.wait_for(ws_unauth.recv(), timeout=3.0)
                self.assertEqual(ctx_exc.exception.rcvd.code, WS_CLOSE_UNAUTHORIZED)

            # 2) Header Authorization: Bearer <token> -> 正常对话
            async with _ws_connect(
                base_uri,
                headers={"Authorization": f"Bearer {secret}"},
            ) as ws_bearer:
                await ws_bearer.send(
                    json.dumps(
                        {"type": "chat", "text": "你好", "session_id": "test"},
                        ensure_ascii=False,
                    )
                )
                deltas, done = await _collect_reply_frames(ws_bearer)
                self.assertGreaterEqual(len(deltas), 1)
                self.assertEqual(done.get("type"), "done")
                self.assertIn(done.get("emotion"), EMOTIONS)

            # 3) URL Query ?token=<token> -> 正常对话
            async with _ws_connect(f"{base_uri}/?token={secret}") as ws_query:
                await ws_query.send(
                    json.dumps(
                        {"type": "chat", "text": "你好", "session_id": "test"},
                        ensure_ascii=False,
                    )
                )
                deltas, done = await _collect_reply_frames(ws_query)
                self.assertGreaterEqual(len(deltas), 1)
                self.assertEqual(done.get("type"), "done")
                self.assertIn(done.get("emotion"), EMOTIONS)


if __name__ == "__main__":
    unittest.main(verbosity=2)
