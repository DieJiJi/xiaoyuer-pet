"""内置只读技能：tell_time（返回当前本地时间与日期）。"""
from __future__ import annotations

from datetime import datetime
from typing import Any

_WEEKDAYS_ZH = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")


def run(args: dict[str, Any]) -> dict[str, Any]:
    now = datetime.now()
    weekday = _WEEKDAYS_ZH[now.weekday()]
    date_str = now.strftime("%Y年%m月%d日")
    time_str = now.strftime("%H:%M")
    msg = f"现在是 {date_str} {weekday} {time_str}"
    speak = f"现在是{now.hour}点{now.minute:02d}分，今天是{now.month}月{now.day}日{weekday}。"
    return {
        "ok": True,
        "status": "ok",
        "message": msg,
        "speak": speak,
        "data": {
            "iso": now.isoformat(timespec="seconds"),
            "date": now.strftime("%Y-%m-%d"),
            "time": time_str,
            "weekday": weekday,
        },
    }
