"""内置表现层技能：play_motion（触发桌面壳播放指定动作片段或情绪）。"""
from __future__ import annotations

import re
from typing import Any

_SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
_VALID_STATES = frozenset({"idle", "listening", "thinking", "speaking", "happy", "sad", "sleepy", "excited", "calm", "shy"})


def run(args: dict[str, Any], ctx: Any = None) -> dict[str, Any]:
    clip_id = args.get("clip_id") if isinstance(args, dict) else None
    state = args.get("state") if isinstance(args, dict) else None

    norm_clip: str | None = None
    norm_state: str | None = None

    if clip_id is not None:
        if not isinstance(clip_id, str) or not _SAFE_ID_RE.match(clip_id.strip()):
            return {
                "ok": False,
                "status": "invalid_args",
                "message": "clip_id 格式无效",
            }
        norm_clip = clip_id.strip()

    if state is not None:
        if not isinstance(state, str) or state.strip().lower() not in _VALID_STATES:
            return {
                "ok": False,
                "status": "invalid_args",
                "message": "state 不在允许范围内",
            }
        norm_state = state.strip().lower()

    if norm_clip is None and norm_state is None:
        norm_clip = "idle_stretch_01"

    trigger = getattr(ctx, "trigger_motion", None) if ctx is not None else None
    if not callable(trigger):
        return {
            "ok": False,
            "status": "no_shell",
            "message": "桌面动作通道未就绪，未能播放动作",
            "data": {"clip_id": norm_clip, "state": norm_state},
        }
    trigger(clip_id=norm_clip, state=norm_state)

    label = norm_clip or norm_state or "default"
    return {
        "ok": True,
        "status": "ok",
        "message": f"已触发动作：{label}",
        "data": {"clip_id": norm_clip, "state": norm_state},
    }
