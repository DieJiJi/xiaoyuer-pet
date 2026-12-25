"""
AstrBot 插件 `astrbot_plugin_local_node` 桌宠桥接独立集成模块。

对外仅暴露两个生命周期协程函数，供插件 `main.py` 在 `initialize` / `terminate` 中调用：
- `await start_pet_bridge(context, config)`
- `await stop_pet_bridge()`
"""
from __future__ import annotations

import asyncio
import logging
import weakref
from collections.abc import Mapping
from typing import Any

try:
    from astrbot.api import logger  # type: ignore[import-not-found]
except ImportError:
    logger = logging.getLogger("astrbot_plugin_local_node.pet_bridge")

try:
    from .astrbot_reply import AstrBotReplyBridge, ReplyBridgeConfig
    from .bridge_server import BridgeServer
except ImportError:
    from astrbot_reply import AstrBotReplyBridge, ReplyBridgeConfig  # type: ignore[no-redef]
    from bridge_server import BridgeServer  # type: ignore[no-redef]

PET_BRIDGE_HOST = "0.0.0.0"
PET_BRIDGE_PORT = 18765

_bridge_server: BridgeServer | None = None
_reply_bridge: AstrBotReplyBridge | None = None
_loop_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)


def _get_lifecycle_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _loop_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _loop_locks[loop] = lock
    return lock


def _read_config_str(config: Any, key: str) -> str:
    """从 AstrBotConfig / dict / 配置对象中安全读取字符串配置项。"""
    if config is None:
        return ""
    if isinstance(config, Mapping):
        val = config.get(key)
    elif hasattr(config, "get") and callable(config.get):
        val = config.get(key)
    else:
        val = getattr(config, key, None)
    if val is None:
        return ""
    return str(val).strip()


async def _stop_unlocked() -> None:
    global _bridge_server, _reply_bridge
    server = _bridge_server
    _bridge_server = None
    _reply_bridge = None
    if server is not None:
        await server.stop()
        logger.info("pet_bridge: 桌宠 WebSocket 对接桥已停止")


async def start_pet_bridge(
    context: Any,
    config: Any,
    *,
    host: str = PET_BRIDGE_HOST,
    port: int = PET_BRIDGE_PORT,
) -> BridgeServer | None:
    """
    组装并启动桌宠 WebSocket 对接桥（默认监听 0.0.0.0:18765）。

    - `pet_bridge_token`: 必填鉴权 Token，为空时拒绝启动并记录错误日志，返回 None。
    - `pet_owner_umo`: 主人会话 UMO（用于与 QQ 私聊共享同一会话历史与人格）。
    """
    global _bridge_server, _reply_bridge

    async with _get_lifecycle_lock():
        # 若存在热重载残留的旧实例，先释放端口
        if _bridge_server is not None:
            await _stop_unlocked()

        token = _read_config_str(config, "pet_bridge_token")
        if not token:
            logger.error(
                "pet_bridge: 配置项 pet_bridge_token 为空，拒绝启动桌宠 WebSocket 对接桥"
            )
            return None

        owner_umo = _read_config_str(config, "pet_owner_umo")
        if not owner_umo:
            logger.warning(
                "pet_bridge: 未配置 pet_owner_umo，默认会话将使用独立会话历史（不与 QQ 私聊互通）"
            )

        reply_bridge = AstrBotReplyBridge(
            context=context,
            config=ReplyBridgeConfig(
                owner_umo_override=owner_umo,
            ),
        )
        server = BridgeServer(
            host=host,
            port=port,
            generate_reply=reply_bridge.generate_reply,
            auth_token=token,
            require_auth=True,
        )
        await server.start()

        _reply_bridge = reply_bridge
        _bridge_server = server
        logger.info(
            f"pet_bridge: 桌宠 WebSocket 对接桥已启动 ws://{host}:{server.port} "
            f"(owner_umo={owner_umo or '<default>'})"
        )
        return server


async def stop_pet_bridge() -> None:
    """停止桌宠 WebSocket 对接桥并释放端口（幂等，未启动时调用不报错）。"""
    async with _get_lifecycle_lock():
        await _stop_unlocked()


def get_pet_bridge_server() -> BridgeServer | None:
    """返回当前运行中的 BridgeServer 实例（未启动时为 None）。"""
    return _bridge_server
