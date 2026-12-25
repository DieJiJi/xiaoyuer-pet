"""内置只读技能：system_info（仅采集时间/基础电量/CPU核心与短时负载，绝不读取敏感数据）。"""
from __future__ import annotations

import ctypes
import os
import platform
import sys
import time
from datetime import datetime
from typing import Any, Optional


def _read_windows_battery() -> dict[str, Any]:
    if sys.platform != "win32":
        return {"available": False, "percent": None, "charging": None}

    class SYSTEM_POWER_STATUS(ctypes.Structure):
        _fields_ = [
            ("ACLineStatus", ctypes.c_byte),
            ("BatteryFlag", ctypes.c_byte),
            ("BatteryLifePercent", ctypes.c_byte),
            ("SystemStatusFlag", ctypes.c_byte),
            ("BatteryLifeTime", ctypes.c_ulong),
            ("BatteryFullLifeTime", ctypes.c_ulong),
        ]

    status = SYSTEM_POWER_STATUS()
    try:
        ok = ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status))
    except Exception:
        return {"available": False, "percent": None, "charging": None}
    if not ok:
        return {"available": False, "percent": None, "charging": None}

    pct = int(status.BatteryLifePercent) & 0xFF
    ac = int(status.ACLineStatus) & 0xFF
    flag = int(status.BatteryFlag) & 0xFF
    if pct > 100 or flag == 128:  # 无电池（如台式机）或未知
        return {"available": False, "percent": None, "charging": ac == 1}
    return {
        "available": True,
        "percent": pct,
        "charging": ac == 1,
    }


def _read_windows_cpu_percent(sample_sec: float = 0.08) -> Optional[float]:
    if sys.platform != "win32":
        return None

    class FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]

    def _to_int(ft: FILETIME) -> int:
        return (ft.dwHighDateTime << 32) | ft.dwLowDateTime

    def _snap() -> Optional[tuple[int, int, int]]:
        idle, kernel, user = FILETIME(), FILETIME(), FILETIME()
        try:
            ok = ctypes.windll.kernel32.GetSystemTimes(
                ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)
            )
        except Exception:
            return None
        if not ok:
            return None
        return _to_int(idle), _to_int(kernel), _to_int(user)

    s1 = _snap()
    if s1 is None:
        return None
    time.sleep(sample_sec)
    s2 = _snap()
    if s2 is None:
        return None
    d_idle = s2[0] - s1[0]
    d_total = (s2[1] - s1[1]) + (s2[2] - s1[2])
    if d_total <= 0:
        return 0.0
    busy = max(0.0, min(100.0, (1.0 - d_idle / d_total) * 100.0))
    return round(busy, 1)


def run(args: dict[str, Any]) -> dict[str, Any]:
    now_str = datetime.now().strftime("%H:%M:%S")
    os_name = platform.system() or "Unknown"
    cpu_count = os.cpu_count() or 1
    cpu_pct = _read_windows_cpu_percent()
    battery = _read_windows_battery()

    parts = [f"时间 {now_str}"]
    if battery.get("available") and battery.get("percent") is not None:
        chg = "充电中" if battery.get("charging") else "电池供电"
        parts.append(f"电量 {battery['percent']}%（{chg}）")
    else:
        parts.append("电源 交流供电/无电池")

    if cpu_pct is not None:
        parts.append(f"CPU {cpu_pct}%（{cpu_count}核）")
    else:
        parts.append(f"CPU {cpu_count}核")

    summary = " · ".join(parts)
    speak_parts = [f"现在时间是{now_str[:5]}"]
    if battery.get("available") and battery.get("percent") is not None:
        speak_parts.append(f"电量百分之{battery['percent']}")
    if cpu_pct is not None:
        speak_parts.append(f"CPU使用率大约百分之{int(round(cpu_pct))}")
    speak = "，".join(speak_parts) + "。"

    return {
        "ok": True,
        "status": "ok",
        "message": summary,
        "speak": speak,
        "data": {
            "time": now_str,
            "os": os_name,
            "cpu_cores": cpu_count,
            "cpu_percent": cpu_pct,
            "battery": battery,
        },
    }
