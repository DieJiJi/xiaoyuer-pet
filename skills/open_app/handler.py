"""内置敏感技能：open_app（封装现有 whitelist.AppWhitelist，绝不绕过白名单）。"""
from __future__ import annotations

from typing import Any


def run(args: dict[str, Any], ctx: Any = None) -> dict[str, Any]:
    wl = getattr(ctx, "whitelist", None) if ctx is not None else None
    if wl is None:
        return {
            "ok": False,
            "status": "not_configured",
            "message": "应用白名单未初始化",
            "speak": "应用白名单还没有初始化，暂时没法打开软件。",
        }

    raw_name = args.get("name") if isinstance(args, dict) else None
    available = wl.names() if hasattr(wl, "names") else []

    if not isinstance(raw_name, str) or not raw_name.strip():
        if len(available) == 1:
            raw_name = available[0]
        elif not available:
            return {
                "ok": False,
                "status": "not_whitelisted",
                "message": "当前白名单里还没有配置可打开的应用",
                "speak": "白名单里还没有配置可打开的应用哦。",
                "data": {"available_apps": []},
            }
        else:
            joined = "、".join(available[:6])
            return {
                "ok": False,
                "status": "missing_arg",
                "message": f"请指定要打开的白名单应用：{joined}",
                "speak": f"目前白名单里有 {joined}，请告诉我具体要打开哪一个哦。",
                "data": {"available_apps": available},
            }

    res = wl.open_app(raw_name.strip())
    if res.ok:
        return {
            "ok": True,
            "status": "ok",
            "message": f"已打开：{res.name}",
            "speak": f"已经帮你打开{res.name}啦。",
            "data": {"name": res.name, "pid": res.pid},
        }
    shown = res.name or raw_name.strip()
    reason = res.reason or "execution_error"
    if reason == "not_whitelisted":
        speak = f"{shown}不在白名单里，我不能帮你打开它哦。"
    elif reason == "cooldown":
        speak = f"刚刚才打开过{shown}，稍微等一下再试哦。"
    else:
        speak = f"没能帮你打开{shown}。"
    return {
        "ok": False,
        "status": reason,
        "message": f"无法打开 {shown}（{reason}）",
        "speak": speak,
        "data": {"name": res.name, "reason": res.reason, "available_apps": available},
    }
