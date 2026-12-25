"""
pet_bridge.py 本地 Mock 集成测试（纯本地回环，不连接任何远程服务器）。

覆盖：
1. pet_bridge_token 缺失或为空白时：start_pet_bridge 拒绝启动并打错误日志，不抛异常；stop_pet_bridge 安全幂等。
2. pet_bridge_token 非空 + pet_owner_umo 配置时：start_pet_bridge 在本地 18765 端口启动，
   联动 BridgeServer + AstrBotReplyBridge 完成鉴权、流式回复、[[META:...]] 剥离与 pet_owner_umo 历史写回，
   stop_pet_bridge 正常关闭并释放端口。
3. 模拟作为 AstrBot 插件子模块（包相对导入）调用 initialize / terminate 生命周期不报错。
"""
from __future__ import annotations

import importlib.util
import json
import sys
import types
import unittest
from pathlib import Path

import pet_bridge
from bridge_server import EMOTIONS, WS_CLOSE_UNAUTHORIZED
from test_bridge import (
     _MockAstrBotContext,
    _collect_reply_frames,
    _ws_connect,
)
from websockets.exceptions import ConnectionClosed


class PetBridgeLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self) -> None:
        await pet_bridge.stop_pet_bridge()

    async def test_empty_token_refuses_start_and_logs(self) -> None:
        """token 为空或仅空白字符时拒绝启动、打日志且 stop 不报错。"""
        ctx = _MockAstrBotContext()

        for bad_cfg in ({}, {"pet_bridge_token": ""}, {"pet_bridge_token": "   "}, None):
            with self.assertLogs("astrbot_plugin_local_node.pet_bridge", level="ERROR") as cm:
                server = await pet_bridge.start_pet_bridge(ctx, bad_cfg)
            self.assertIsNone(server)
            self.assertIsNone(pet_bridge.get_pet_bridge_server())
            self.assertTrue(
                any("pet_bridge_token" in line for line in cm.output),
                f"日志未提示 pet_bridge_token 为空: {cm.output}",
            )
            # 未启动状态下调用 stop 不应报错
            await pet_bridge.stop_pet_bridge()

    async def test_start_and_stop_on_port_18765_with_mock_astrbot(self) -> None:
        """正常配置下在 18765 端口启动、完成带鉴权对话并映射到 pet_owner_umo，随后正常停止。"""
        ctx = _MockAstrBotContext()
        token = "local-mock-token-18765"
        owner_umo = "aiocqhttp:FriendMessage:987654321"
        config = {
            "pet_bridge_token": token,
            "pet_owner_umo": owner_umo,
        }

        server = await pet_bridge.start_pet_bridge(ctx, config)
        self.assertIsNotNone(server)
        assert server is not None
        self.assertEqual(server.port, 18765)
        self.assertIs(pet_bridge.get_pet_bridge_server(), server)

        uri = "ws://127.0.0.1:18765"

        # 1) 无 token 连接被 4401 拒绝
        async with _ws_connect(uri) as ws_unauth:
            err = json.loads(await ws_unauth.recv())
            self.assertEqual(err.get("code"), "unauthorized")
            with self.assertRaises(ConnectionClosed) as exc_ctx:
                await ws_unauth.recv()
            self.assertEqual(exc_ctx.exception.rcvd.code, WS_CLOSE_UNAUTHORIZED)

        # 2) 携带正确 token + 默认 session_id -> 命中 pet_owner_umo 并流式返回
        async with _ws_connect(uri, headers={"Authorization": f"Bearer {token}"}) as ws:
            await ws.send(
                json.dumps(
                    {"type": "chat", "text": "你好", "session_id": "default"},
                    ensure_ascii=False,
                )
            )
            deltas, done = await _collect_reply_frames(ws)

        self.assertEqual([d["text"] for d in deltas], ["你好呀！", "见到你真开心。"])
        self.assertEqual(done.get("type"), "done")
        self.assertIn(done.get("emotion"), EMOTIONS)
        self.assertEqual(done.get("emotion"), "happy")
        self.assertEqual(done.get("action"), {"type": "open_app", "name": "微信"})

        # 验证会话历史写回到了 pet_owner_umo
        saved_hist = ctx.conversations.saved[(owner_umo, "cid-test-001")]
        self.assertEqual(
            saved_hist,
            [
                {"role": "user", "content": "你好"},
                {"role": "assistant", "content": "你好呀！见到你真开心。"},
            ],
        )

        # 3) 停止并重复调用 stop 验证幂等
        await pet_bridge.stop_pet_bridge()
        self.assertIsNone(pet_bridge.get_pet_bridge_server())
        await pet_bridge.stop_pet_bridge()

    async def test_plugin_package_relative_import_lifecycle(self) -> None:
        """模拟云端插件包 astrbot_plugin_local_node 相对导入及 Star 插件 initialize/terminate 调用。"""
        pkg_name = "_mock_astrbot_plugin_local_node"
        base_dir = Path(__file__).resolve().parent

        pkg = types.ModuleType(pkg_name)
        pkg.__path__ = [str(base_dir)]  # type: ignore[attr-defined]
        sys.modules[pkg_name] = pkg

        loaded_submodules: list[str] = [pkg_name]
        try:
            for mod_short in ("bridge_server", "astrbot_reply", "pet_bridge"):
                full_name = f"{pkg_name}.{mod_short}"
                spec = importlib.util.spec_from_file_location(
                    full_name,
                    base_dir / f"{mod_short}.py",
                )
                assert spec is not None and spec.loader is not None
                mod = importlib.util.module_from_spec(spec)
                sys.modules[full_name] = mod
                loaded_submodules.append(full_name)
                spec.loader.exec_module(mod)

            pkg_pet_bridge = sys.modules[f"{pkg_name}.pet_bridge"]

            class MockLocalNodePlugin:
                def __init__(self, context: object, config: dict[str, str]) -> None:
                    self.context = context
                    self.config = config

                async def initialize(self) -> None:
                    await pkg_pet_bridge.start_pet_bridge(self.context, self.config)

                async def terminate(self) -> None:
                    await pkg_pet_bridge.stop_pet_bridge()

            plugin = MockLocalNodePlugin(
                context=_MockAstrBotContext(),
                config={
                    "pet_bridge_token": "pkg-token-18765",
                    "pet_owner_umo": "aiocqhttp:FriendMessage:112233",
                },
            )
            await plugin.initialize()
            try:
                srv = pkg_pet_bridge.get_pet_bridge_server()
                self.assertIsNotNone(srv)
                self.assertEqual(srv.port, 18765)
            finally:
                await plugin.terminate()
                self.assertIsNone(pkg_pet_bridge.get_pet_bridge_server())
        finally:
            for name in reversed(loaded_submodules):
                sys.modules.pop(name, None)


if __name__ == "__main__":
    unittest.main(verbosity=2)
