"""内置只读窗口技能：focus_app（将白名单中正在运行的应用窗口切换到前台）。"""
from __future__ import annotations

from typing import Any


def run(args: dict[str, Any], ctx: Any = None) -> dict[str, Any]:
    wl = getattr(ctx, "whitelist", None) if ctx is not None else None
    if wl is None or not hasattr(wl, "focus_app"):
        return {
            "ok": False,
            "status": "not_configured",
            "message": "应用白名单未初始化，无法切换窗口",
            "speak": "应用白名单还没有初始化，暂时没法切换窗口。",
        }

    raw_name = args.get("name") if isinstance(args, dict) else None
    available = wl.names() if hasattr(wl, "names") else []

    if not isinstance(raw_name, str) or not raw_name.strip():
        return {
            "ok": False,
            "status": "missing_arg",
            "message": "请指定要切换的白名单应用名称",
            "speak": "请告诉我要切换到哪一个软件哦。",
            "data": {"available_apps": available},
        }

    target_name = raw_name.strip()
    res = wl.focus_app(target_name)
    if res.ok:
        return {
            "ok": True,
            "status": "ok",
            "message": f"已切换到：{res.name}",
            "speak": f"已切到{res.name}。",
            "data": {"name": res.name, "hwnd_count": res.hwnd_count},
        }

    shown = res.name or target_name
    reason = res.reason or "execution_error"
    if reason == "not_whitelisted":
        msg = f"无法切换 {shown}：不在白名单内"
        speak = f"{shown}不在白名单里，我不能切换它哦。"
    elif reason == "not_running":
        msg = f"{shown} 当前未在运行"
        speak = f"{shown}现在还没运行呢。"
    elif reason == "no_window":
        msg = f"{shown} 当前没有可切换的窗口"
        speak = f"{shown}现在没有可切换出来的窗口。"
    else:
        msg = f"未能切换到 {shown}（{reason}）"
        speak = f"没能切换到{shown}。"

    return {
        "ok": False,
        "status": reason,
        "message": msg,
        "speak": speak,
        "data": {"name": shown, "reason": reason, "available_apps": available},
    }
