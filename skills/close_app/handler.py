"""内置敏感技能：close_app（封装 whitelist.AppWhitelist.close_app，仅限白名单应用，诚实汇报实际结果）。"""
from __future__ import annotations

from typing import Any


def run(args: dict[str, Any], ctx: Any = None) -> dict[str, Any]:
    wl = getattr(ctx, "whitelist", None) if ctx is not None else None
    if wl is None or not hasattr(wl, "close_app"):
        return {
            "ok": False,
            "status": "not_configured",
            "message": "应用白名单未初始化，无法关闭应用",
            "speak": "应用白名单还没有初始化，我暂时没法帮你关闭软件。",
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
                "message": "当前白名单里还没有配置可关闭的应用",
                "speak": "白名单里还没有登记可关闭的应用哦。",
                "data": {"available_apps": []},
            }
        else:
            joined = "、".join(available[:6])
            return {
                "ok": False,
                "status": "missing_arg",
                "message": f"请指定要关闭的白名单应用：{joined}",
                "speak": f"目前白名单里有 {joined}，请告诉我具体要关闭哪一个哦。",
                "data": {"available_apps": available},
            }

    graceful_timeout = 3.0
    if isinstance(args, dict) and args.get("graceful_timeout_sec") is not None:
        raw_timeout = args.get("graceful_timeout_sec")
        if isinstance(raw_timeout, (int, float)) and not isinstance(raw_timeout, bool):
            graceful_timeout = max(0.2, min(6.0, float(raw_timeout)))

    target_name = raw_name.strip()
    res = wl.close_app(target_name, graceful_timeout_sec=graceful_timeout)

    if res.ok:
        pid_count = len(res.closed_pids)
        if res.method == "graceful":
            msg = f"已关闭：{res.name}"
            speak = f"已经帮你把{res.name}关掉啦。"
        else:
            msg = f"已结束后台进程：{res.name}（{pid_count}个进程）"
            speak = f"已经帮你把{res.name}的后台进程关掉啦。"
        return {
            "ok": True,
            "status": "ok",
            "message": msg,
            "speak": speak,
            "data": {
                "name": res.name,
                "method": res.method,
                "reason": res.reason,
                "closed_pids": list(res.closed_pids),
                "remaining_pids": list(res.remaining_pids),
            },
        }

    shown = res.name or target_name
    reason = res.reason or "execution_error"
    if reason == "not_running":
        msg = f"{shown} 当前未在运行"
        speak = f"{shown}现在并没有在运行哦。"
    elif reason == "not_whitelisted":
        msg = f"无法关闭 {shown}：不在白名单内"
        speak = f"{shown}不在白名单里，我不能随便关闭它哦。"
    elif reason == "access_denied":
        msg = f"未能关闭 {shown}：权限不足（仍有 {len(res.remaining_pids)} 个进程在运行）"
        speak = f"没能把{shown}关掉，可能权限不足，需要你手动关闭一下。"
    elif reason == "still_running":
        msg = f"未能完全关闭 {shown}（仍有 {len(res.remaining_pids)} 个进程在运行）"
        speak = f"没能把{shown}完全关掉，还有后台进程在运行，建议你手动检查一下。"
    elif reason == "cooldown":
        msg = f"关闭 {shown} 冷却中，请稍后再试"
        speak = f"刚刚才操作过{shown}，稍微等一下再试哦。"
    else:
        msg = f"无法关闭 {shown}（{reason}）"
        speak = f"没能帮你关闭{shown}。"

    return {
        "ok": False,
        "status": reason,
        "message": msg,
        "speak": speak,
        "data": {
            "name": shown,
            "method": res.method,
            "reason": reason,
            "closed_pids": list(res.closed_pids),
            "remaining_pids": list(res.remaining_pids),
            "available_apps": available,
        },
    }
