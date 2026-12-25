"""内置音量与媒体控制技能：纯标准库 ctypes user32.keybd_event，无外部依赖。"""
from __future__ import annotations

import ctypes
import sys
import time
from collections.abc import Callable
from typing import Any

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002

ACTION_VK_MAP: dict[str, tuple[int, str, str]] = {
    "volume_mute": (0xAD, "已切换静音", "已切换静音状态。"),
    "volume_down": (0xAE, "已调小音量", "音量调小一点啦。"),
    "volume_up": (0xAF, "已调大音量", "音量调大一点啦。"),
    "next_track": (0xB0, "已切到下一首", "切到下一首啦。"),
    "prev_track": (0xB1, "已切到上一首", "切回上一首啦。"),
    "stop": (0xB2, "已停止播放", "已停止播放。"),
    "play_pause": (0xB3, "已切换播放/暂停", "好哒，已切换播放状态。"),
}


def send_virtual_key(vk_code: int, repeat: int = 1) -> bool:
    """向 Windows 发送多媒体虚拟键（仅 stdlib ctypes）。"""
    if sys.platform != "win32":
        return False
    user32 = ctypes.windll.user32
    for idx in range(max(1, repeat)):
        user32.keybd_event(vk_code, 0, KEYEVENTF_EXTENDEDKEY, 0)
        user32.keybd_event(vk_code, 0, KEYEVENTF_EXTENDEDKEY | KEYEVENTF_KEYUP, 0)
        if idx + 1 < repeat:
            time.sleep(0.015)
    return True


def run(args: dict[str, Any], ctx: Any = None) -> dict[str, Any]:
    if not isinstance(args, dict):
        return {
            "ok": False,
            "status": "invalid_args",
            "message": "参数无效",
            "speak": "媒体控制参数不对哦。",
        }

    raw_action = args.get("action")
    action = raw_action.strip().lower() if isinstance(raw_action, str) else ""
    if action not in ACTION_VK_MAP:
        return {
            "ok": False,
            "status": "invalid_args",
            "message": f"不支持的媒体动作：{action or '空'}",
            "speak": "不支持这个音量或媒体指令哦。",
            "data": {"supported_actions": sorted(ACTION_VK_MAP.keys())},
        }

    vk_code, msg, speak = ACTION_VK_MAP[action]
    steps = 1
    if action in ("volume_up", "volume_down"):
        raw_steps = args.get("steps", 3)
        if isinstance(raw_steps, int) and not isinstance(raw_steps, bool):
            steps = max(1, min(10, raw_steps))
        else:
            steps = 3

    sender: Callable[[int, int], bool] = send_virtual_key
    injected = getattr(ctx, "key_sender", None) if ctx is not None else None
    if callable(injected):
        sender = injected

    ok = bool(sender(vk_code, steps))
    if not ok:
        return {
            "ok": False,
            "status": "unsupported_platform",
            "message": "当前平台不支持发送系统媒体键",
            "speak": "当前系统不支持控制媒体键哦。",
            "data": {"action": action, "vk_code": vk_code},
        }

    return {
        "ok": True,
        "status": "ok",
        "message": msg,
        "speak": speak,
        "data": {"action": action, "vk_code": vk_code, "steps": steps},
    }
