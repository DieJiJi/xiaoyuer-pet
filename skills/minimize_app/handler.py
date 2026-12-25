"""内置只读窗口技能：minimize_app（将白名单中正在运行的应用窗口最小化）。"""
from __future__ import annotations

from typing import Any


def run(args: dict[str, Any], ctx: Any = None) -> dict[str, Any]:
    wl = getattr(ctx, "whitelist", None) if ctx is not None else None
    if wl is None or not hasattr(wl, "minimize_app"):
        return {
            "ok": False,
            "status": "not_configured",
            "message": "应用白名单未初始化，无法最小化窗口",
            "speak": "应用白名单还没有初始化，暂时没法最小化窗口。",
        }

    raw_name = args.get("name") if isinstance(args, dict) else None
    available = wl.names() if hasattr(wl, "names") else []

    if not isinstance(raw_name, str) or not raw_name.strip():
        return {
            "ok": False,
            "status": "missing_arg",
            "message": "请指定要最小化的白名单应用名称",
            "speak": "请告诉我要最小化哪一个软件哦。",
            "data": {"available_apps": available},
        }

    target_name = raw_name.strip()
    res = wl.minimize_app(target_name)
    if res.ok:
        return {
            "ok": True,
            "status": "ok",
            "message": f"已最小化：{res.name}",
            "speak": f"已把{res.name}最小化啦。",
            "data": {"name": res.name, "hwnd_count": res.hwnd_count},
        }

    shown = res.name or target_name
    reason = res.reason or "execution_error"
    if reason == "not_whitelisted":
        msg = f"无法最小化 {shown}：不在白名单内"
        speak = f"{shown}不在白名单里，我不能操作它哦。"
    elif reason == "not_running":
        msg = f"{shown} 当前未在运行"
        speak = f"{shown}现在并没有在运行哦。"
    elif reason == "no_window":
        msg = f"{shown} 当前没有可最小化的可见窗口"
        speak = f"{shown}现在没有可见窗口可以最小化。"
    else:
        msg = f"未能最小化 {shown}（{reason}）"
        speak = f"没能最小化{shown}。"

    return {
        "ok": False,
        "status": reason,
        "message": msg,
        "speak": speak,
        "data": {"name": shown, "reason": reason, "available_apps": available},
    }
