# voice_service.py
"""
小鱼儿桌宠 包2 —— 本地语音链路服务。

链路：麦克风 -> 能量 VAD 断句 -> 云端流式 ASR（可插拔适配器）-> 云端对接桥 WebSocket
      -> 流式回复按标点切句 -> 本地 GPT-SoVITS HTTP TTS（菲比音色）-> 播放队列
      -> done.action(open_app) 交给 whitelist.py 执行。
打断（barge-in）：播放/回复进行中检测到用户开口，立即停止播放并取消当前回复。

运行：
  python voice_service.py --config config.json            # 麦克风模式
  python voice_service.py --config config.json --text 你好  # 跳过麦克风和 ASR，测云端+TTS+播放
  python voice_service.py --list-devices                  # 列出音频设备

依赖：numpy、websockets（>=12）、sounddevice（仅麦克风/播放需要，惰性导入）。
"""
from __future__ import annotations

import abc
import argparse
import asyncio
import contextlib
import copy
import http.client
import io
import json
import logging
import math
import os
import queue
import re
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import wave
from collections import OrderedDict, deque
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Optional

import numpy as np
from websockets.exceptions import ConnectionClosed

try:  # websockets >= 13 新 asyncio 实现
    from websockets.asyncio.client import connect as ws_connect
    _WS_HEADER_KW = "additional_headers"
except ImportError:  # pragma: no cover - 旧版 websockets
    from websockets import connect as ws_connect  # type: ignore[no-redef]
    _WS_HEADER_KW = "extra_headers"

from local_router import (
    LocalEventFeed,
    LocalFastPathRouter,
    RouteMatch,
    generate_local_chat_outcome,
    generate_local_chat_reply,
    is_stop_speech_utterance,
    match_confirm_decision,
    match_confirm_utterance,
)
from shell_ws import ShellWSServer, ShellWebServer
from skill_runtime import (
    SkillDispatcher,
    SkillRegistry,
    SkillResult,
    default_skills_dir,
    extract_skill_call_from_done,
    load_skills_with_fallback,
    resolve_skills_dir,
    seed_builtin_skills,
)
from whitelist import AppWhitelist

log = logging.getLogger("voice")


# =====================================================================
# 配置
# =====================================================================

class ConfigError(Exception):
    pass


DEFAULT_CONFIG: dict[str, Any] = {
    "log_level": "INFO",
    "mode": "local",
    "bridge": {
        "enabled": False,
        "url": "ws://127.0.0.1:18765",
        "token": "",
        "token_env": "PET_BRIDGE_TOKEN",
        "session_id": "default",
        "connect_timeout": 10.0,
        "reply_timeout": 90.0,
    },
    "deepseek": {
        "base_url": "https://api.deepseek.com/v1",
        "api_key": "",
        "api_key_env": "DEEPSEEK_API_KEY",
        "model": "deepseek-chat",
        "persona_prompt": "你是小鱼儿，主人贴心又活泼的桌面宠物助手。回复自然简短，适合语音朗读。",
        "timeout": 30.0,
        "max_history": 16,
    },
    "audio": {
        "sample_rate": 16000,
        "frame_ms": 30,
        "input_device": None,
        "output_device": None,
    },
    "vad": {
        "start_ms": 120,
        "end_silence_ms": 600,
        "short_end_silence_ms": 380,
        "short_utterance_max_ms": 2200,
        "preroll_ms": 300,
        "max_segment_ms": 20000,
        "min_utterance_ms": 300,
        "min_rms": 300.0,
        "noise_ratio": 3.0,
        "initial_noise_rms": 150.0,
        "noise_adapt": 0.05,
    },
    "barge_in": {
        "enabled": True,
        "threshold_boost": 2.0,
        "echo_ratio": 1.6,
        "echo_hold_ms": 210,
        "text_echo_guard": True,
    },
    "asr": {"provider": "openai_compatible"},
    "tts": {
        "base_url": "http://127.0.0.1:9880",
        "api_version": "v2",
        "ref_audio_path": "",
        "prompt_text": "",
        "prompt_lang": "zh",
        "text_lang": "zh",
        "gpt_weights": "",
        "sovits_weights": "",
        "load_weights_on_start": False,
        "timeout": 60.0,
        "params": {},
    },
    "splitter": {
        "min_chars": 4,
        "soft_max_chars": 40,
        "hard_max_chars": 90,
        "strip_brackets": True,
    },
    "whitelist": {"apps": {}, "aliases": {}, "cooldown_sec": 3.0},
    "skills": {
        "enabled": True,
        "dir": "",
        "confirm_timeout_sec": 15.0,
        "speak_result": True,
        "auto_approve_open_local": False,
        "auto_approve_open_apps": [],
        "auto_approve_close_local": False,
        "auto_approve_type_text": False,
        "type_text_voice_consent": True,
    },
    "fast_path": {
        "enabled": True,
        "cue_mode": "beep",
        "parallel_cue": True,
        "cache_cue_audio": True,
        "cue_cache_max_entries": 64,
    },
    "shell": {
        "enabled": True,
        "host": "127.0.0.1",
        "port": 18766,
        "web_enabled": False,
        "web_port": 18767,
    },
}


def deep_merge(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(dict(base))
    for k, v in override.items():
        if isinstance(v, Mapping) and isinstance(out.get(k), Mapping):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def is_placeholder(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    v = value.strip()
    return (v.startswith("<") and v.endswith(">")) or "YOUR_" in v.upper() or "CHANGE_ME" in v.upper()


def load_config(path: str) -> dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        user = json.load(f)
    if not isinstance(user, Mapping):
        raise ConfigError("config root must be a JSON object")
    return deep_merge(DEFAULT_CONFIG, user)


def normalize_service_mode(mode: Any) -> str:
    val = str(mode or "").strip().lower()
    if val in ("cloud", "deepseek"):
        return val
    return "local"


def resolve_service_mode(cfg: Mapping[str, Any]) -> str:
    """
    解析运行模式（local / cloud / deepseek）：
    - 显式 mode == "deepseek" 时启用 DeepSeek 直连模式（不连 AstrBot Bridge）；
    - 显式 mode == "local" 或 bridge.enabled is False 时为纯本地模式；
    - 显式 mode == "cloud" 且 bridge.enabled 非 False 时启用云端 AstrBot Bridge 模式；
    - 缺省默认为纯本地模式。
    """
    bridge_cfg = cfg.get("bridge") if isinstance(cfg.get("bridge"), Mapping) else {}
    bridge_enabled = bridge_cfg.get("enabled")
    raw_mode = str(cfg.get("mode") or "").strip().lower()
    if raw_mode == "deepseek":
        return "deepseek"
    if raw_mode == "local" or bridge_enabled is False:
        return "local"
    if raw_mode == "cloud":
        return "cloud"
    return "local"


def resolve_secret(cfg: Mapping[str, Any], key: str, env_key: str, *, required: bool, what: str) -> str:
    """优先读配置值（占位符视为空），否则读配置里指定的环境变量名。"""
    val = cfg.get(key) or ""
    if not isinstance(val, str) or is_placeholder(val):
        val = ""
    val = val.strip()
    if not val:
        env_name = cfg.get(env_key)
        if isinstance(env_name, str) and env_name.strip():
            val = os.environ.get(env_name.strip(), "").strip()
    if required and not val:
        raise ConfigError(f"{what} is not configured (set '{key}' or env named by '{env_key}')")
    return val


# =====================================================================
# 音频工具
# =====================================================================

def pcm_to_wav(pcm: bytes, sample_rate: int, channels: int = 1) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(pcm)
    return buf.getvalue()


def decode_wav(data: bytes) -> tuple[np.ndarray, int]:
    """返回 (int16 样本, 采样率)；多声道为 (n, ch)。"""
    with wave.open(io.BytesIO(data), "rb") as w:
        ch, sw, sr = w.getnchannels(), w.getsampwidth(), w.getframerate()
        frames = w.readframes(w.getnframes())
    if sw == 2:
        samples = np.frombuffer(frames, dtype="<i2")
    elif sw == 4:
        samples = (np.frombuffer(frames, dtype="<i4") >> 16).astype(np.int16)
    elif sw == 1:
        samples = ((np.frombuffer(frames, dtype=np.uint8).astype(np.int16) - 128) << 8)
    else:
        raise ValueError(f"unsupported sample width {sw}")
    if ch > 1:
        samples = samples.reshape(-1, ch)
    return samples, sr


def frame_rms(frame: bytes) -> float:
    if not frame:
        return 0.0
    x = np.frombuffer(frame, dtype="<i2").astype(np.float32)
    return float(np.sqrt(np.mean(x * x))) if x.size else 0.0


_BEEP_CACHE: dict[tuple[str, int], bytes] = {}


def synthesize_cue_beep(kind: str = "ok", sample_rate: int = 16000) -> bytes:
    """
    纯本地内存合成极轻柔的短提示音 WAV（<1ms，带淡入淡出防爆音，结果常驻缓存）。
    - ok: 轻快上升双音
    - error: 柔和下降双音
    - confirm: 提示叮咚双音
    """
    norm_kind = kind if kind in ("ok", "error", "confirm") else "ok"
    sr = max(8000, int(sample_rate))
    cache_key = (norm_kind, sr)
    cached = _BEEP_CACHE.get(cache_key)
    if cached is not None:
        return cached

    if norm_kind == "ok":
        notes = ((587.33, 55, 0.22), (880.0, 80, 0.22))
    elif norm_kind == "error":
        notes = ((392.0, 65, 0.22), (293.66, 95, 0.20))
    else:
        notes = ((523.25, 55, 0.20), (659.25, 75, 0.20))

    parts: list[np.ndarray] = []
    gap = np.zeros(max(1, sr * 15 // 1000), dtype=np.float32)
    for idx, (freq, dur_ms, amp) in enumerate(notes):
        n = max(1, sr * dur_ms // 1000)
        t = np.arange(n, dtype=np.float32) / float(sr)
        wave_arr = np.sin(2.0 * math.pi * freq * t) * amp
        fade = min(n // 4, max(1, sr * 8 // 1000))
        if fade > 1:
            ramp = np.linspace(0.0, 1.0, fade, dtype=np.float32)
            wave_arr[:fade] *= ramp
            wave_arr[-fade:] *= ramp[::-1]
        parts.append(wave_arr)
        if idx + 1 < len(notes):
            parts.append(gap)

    pcm = (np.concatenate(parts) * 32767.0).clip(-32768, 32767).astype("<i2").tobytes()
    wav_bytes = pcm_to_wav(pcm, sr)
    _BEEP_CACHE[cache_key] = wav_bytes
    return wav_bytes


class CueAudioCache:
    """线程安全的短提示音 WAV LRU 缓存，避免重复调用 GPT-SoVITS 合成固定短句。"""

    def __init__(self, max_entries: int = 64) -> None:
        self.max_entries = max(1, int(max_entries))
        self._items: OrderedDict[str, bytes] = OrderedDict()
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0

    def get(self, key: str) -> Optional[bytes]:
        if not key:
            return None
        with self._lock:
            val = self._items.get(key)
            if val is not None:
                self._items.move_to_end(key)
                self.hits += 1
                return val
            self.misses += 1
            return None

    def put(self, key: str, wav: bytes) -> None:
        if not key or not wav:
            return
        with self._lock:
            self._items[key] = wav
            self._items.move_to_end(key)
            while len(self._items) > self.max_entries:
                self._items.popitem(last=False)

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)


# =====================================================================
# VAD（能量门限 + 自适应噪声底 + 短指令自适应端点）
# =====================================================================

@dataclass(slots=True)
class VADEvent:
    kind: str            # "start" | "audio" | "end"
    data: bytes = b""    # start: 预录+触发帧；audio: 当前帧；end: 空
    duration_ms: float = 0.0       # end: 有效语音时长（不含尾部静音）
    forced: bool = False           # end: 是否因超长被强制截断
    silence_tail_ms: float = 0.0   # end: 触发断句前等待的静音时长


class EnergyVAD:
    def __init__(
        self,
        sample_rate: int = 16000,
        frame_ms: int = 30,
        start_ms: int = 120,
        end_silence_ms: int = 600,
        short_end_silence_ms: Optional[int] = None,
        short_utterance_max_ms: int = 2200,
        preroll_ms: int = 300,
        max_segment_ms: int = 20000,
        min_rms: float = 300.0,
        noise_ratio: float = 3.0,
        initial_noise_rms: float = 150.0,
        noise_adapt: float = 0.05,
        start_ratio: float = 0.8,
        **_ignored: Any,
    ) -> None:
        self.sample_rate = sample_rate
        self.frame_ms = frame_ms
        self.frame_samples = sample_rate * frame_ms // 1000
        self.frame_bytes = self.frame_samples * 2
        self.start_frames = max(1, math.ceil(start_ms / frame_ms))
        self.start_need = max(1, math.ceil(self.start_frames * start_ratio))
        self.end_frames = max(1, math.ceil(end_silence_ms / frame_ms))
        if short_end_silence_ms is not None and short_end_silence_ms > 0:
            eff_short_ms = min(int(end_silence_ms), int(short_end_silence_ms))
            self.short_end_frames = max(1, math.ceil(eff_short_ms / frame_ms))
        else:
            self.short_end_frames = self.end_frames
        self.short_utterance_max_ms = max(0, int(short_utterance_max_ms))
        self.preroll_frames = max(self.start_frames, math.ceil(preroll_ms / frame_ms))
        self.max_frames = max(self.start_frames + 1, math.ceil(max_segment_ms / frame_ms))
        self.min_rms = float(min_rms)
        self.noise_ratio = float(noise_ratio)
        self.noise_rms = float(initial_noise_rms)
        self.noise_adapt = float(noise_adapt)
        self.boost = 1.0  # 播放时由服务调高，减少扬声器回声误触发
        self.echo_rms = 0.0  # 扬声器实时回声参考能量（带短暂衰减）
        self.echo_ratio = 1.6
        self.echo_hold_frames = max(1, math.ceil(210 / frame_ms))
        self._echo_hold_left = 0
        self._remainder = b""
        self.reset()

    def reset(self) -> None:
        self.in_speech = False
        self._ring: deque[bytes] = deque(maxlen=self.preroll_frames)
        self._flags: deque[bool] = deque(maxlen=self.start_frames)
        self._silence = 0
        self._seg_frames = 0
        self._voiced_frames = 0

    def update_playback_level(self, level: float) -> None:
        """同步扬声器实时播放电平（0.0~1.0），用于播放期间动态抬高回声门限。"""
        lv = max(0.0, min(1.0, float(level or 0.0)))
        if lv > 0.01:
            est_rms = lv * 8000.0
            self.echo_rms = max(est_rms, self.echo_rms * 0.75)
            self._echo_hold_left = self.echo_hold_frames
        elif self._echo_hold_left > 0:
            self.echo_rms *= 0.8

    def clear_echo(self) -> None:
        self.echo_rms = 0.0
        self._echo_hold_left = 0

    @property
    def in_echo_window(self) -> bool:
        return self._echo_hold_left > 0 and self.echo_rms > 0.0

    @property
    def threshold(self) -> float:
        base = max(self.min_rms, self.noise_rms * self.noise_ratio)
        boosted = base * self.boost
        if self._echo_hold_left > 0 and self.echo_rms > 0.0:
            return max(boosted, self.echo_rms * self.echo_ratio)
        return boosted

    def _effective_end_frames(self) -> int:
        if self.short_end_frames < self.end_frames and self.short_utterance_max_ms > 0:
            voiced_ms = self._voiced_frames * self.frame_ms
            if voiced_ms <= self.short_utterance_max_ms:
                return self.short_end_frames
        return self.end_frames

    def process(self, pcm: bytes) -> list[VADEvent]:
        """可接收任意长度的 16-bit 单声道 PCM；内部按帧切分。"""
        data = self._remainder + pcm
        n = len(data) // self.frame_bytes * self.frame_bytes
        self._remainder = data[n:]
        events: list[VADEvent] = []
        for off in range(0, n, self.frame_bytes):
            events.extend(self._process_frame(data[off:off + self.frame_bytes]))
        return events

    def _process_frame(self, frame: bytes) -> list[VADEvent]:
        if self._echo_hold_left > 0:
            self._echo_hold_left -= 1
            if self._echo_hold_left <= 0:
                self.echo_rms = 0.0
            else:
                self.echo_rms *= 0.85
        level = frame_rms(frame)
        voiced = level >= self.threshold
        if not self.in_speech:
            self._ring.append(frame)
            self._flags.append(voiced)
            if not voiced and self.boost == 1.0 and self._echo_hold_left == 0:
                a = self.noise_adapt
                self.noise_rms = self.noise_rms * (1 - a) + level * a
            if sum(self._flags) >= self.start_need:
                self.in_speech = True
                data = b"".join(self._ring)
                self._seg_frames = len(self._ring)
                self._voiced_frames = sum(self._flags)
                self._silence = 0
                self._ring.clear()
                self._flags.clear()
                return [VADEvent("start", data)]
            return []

        self._seg_frames += 1
        self._silence = 0 if voiced else self._silence + 1
        self._voiced_frames += 1 if voiced else 0
        events = [VADEvent("audio", frame)]
        eff_end = self._effective_end_frames()
        if self._silence >= eff_end or self._seg_frames >= self.max_frames:
            forced = self._silence < eff_end
            dur = self._voiced_frames * self.frame_ms  # 有效语音时长（不含预录/静音）
            tail_ms = self._silence * self.frame_ms
            events.append(VADEvent("end", b"", float(dur), forced, float(tail_ms)))
            self.reset()
        return events


# =====================================================================
# 情绪推断兜底（当云端 META 缺失或固定返回 calm 时）
# =====================================================================

VALID_EMOTIONS = frozenset({"calm", "happy", "excited", "sad", "sleepy", "shy"})

_EMOTION_STRONG_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("sleepy", (
        "好困", "困了", "犯困", "想睡", "睡觉", "晚安", "早点睡", "打哈欠", "哈欠",
        "眯一会", "迷糊", "睁不开眼", "睡着", "zzz", "(-.-)", "(_ _)",
    )),
    ("shy", (
        "害羞", "脸红", "捂脸", "不好意思", "怪不好意思", "才不是", "别这样",
        "讨厌啦", "别夸我", "羞死", "扭捏", "///", ">///<", "⁄(⁄", "😳", "🙈", "👉👈",
    )),
    ("excited", (
        "太棒了", "好耶", "芜湖", "冲呀", "冲冲冲", "哇塞", "绝了", "超开心",
        "太厉害了", "激动", "迫不及待", "超期待", "太赞了", "厉害呀", "耶！",
        "🎉", "🔥", "✨", "(*≧ω≦)", "ヽ(✿ﾟ▽ﾟ)ノ",
    )),
    ("sad", (
        "难过", "伤心", "委屈", "呜呜", "叹气", "抱歉", "对不起", "失落",
        "不开心", "心疼", "好可惜", "遗憾", "反省", "qaq", "qvq", "t_t", "t^t",
        ";_;", "😢", "😭", "🥺", "😔",
    )),
    ("happy", (
        "哈哈", "嘻嘻", "嘿嘿", "开心", "高兴", "喜欢", "真好", "太好了",
        "愉快", "笑死", "好乖", "乖啦", "可爱", "没问题", "交给我", "谢谢",
        "^_^", "^o^", "≧▽≦", "😊", "😄", "😁", "❤️", "♥", "♪",
    )),
)

_EMOTION_WEAK_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("sleepy", ("困", "累了", "休息", "梦里", "睡")),
    ("shy", ("哼", "笨蛋", "夸", "小声", "才没")),
    ("excited", ("哇", "奖励", "赌一把", "出发", "期待", "耶")),
    ("sad", ("无奈", "算了", "可惜", "忘", "记不清", "没听你说过", "不知道", "・_・;", ">_<")),
    ("happy", ("不错", "棒", "当然", "笑", "呀~", "啦~", "嘛~", "呀～", "啦～", "嘛～", "☆")),
)


def infer_emotion_from_text(text: str) -> str:
    """基于关键词、颜文字、表情符号与标点的本地情绪启发式推断。"""
    if not isinstance(text, str) or not text.strip():
        return "calm"
    lowered = text.lower()
    scores: dict[str, int] = {
        "sleepy": 0,
        "shy": 0,
        "excited": 0,
        "sad": 0,
        "happy": 0,
    }
    for emo, patterns in _EMOTION_STRONG_PATTERNS:
        for pat in patterns:
            if pat in lowered:
                scores[emo] += 3
    for emo, patterns in _EMOTION_WEAK_PATTERNS:
        for pat in patterns:
            if pat in lowered:
                scores[emo] += 1

    excl = text.count("!") + text.count("！")
    if excl >= 2:
        scores["excited"] += 2
    elif excl == 1:
        scores["happy"] += 1
    if text.count("~") + text.count("～") >= 2:
        scores["happy"] += 1
    if "……" in text or "..." in text:
        scores["sad"] += 1

    best_emo = "calm"
    best_score = 0
    # 按优先级打破平手（更鲜明的情绪优先）
    for emo in ("sleepy", "shy", "excited", "sad", "happy"):
        if scores[emo] > best_score:
            best_score = scores[emo]
            best_emo = emo
    return best_emo if best_score >= 2 else "calm"


def resolve_reply_emotion(meta_emotion: Any, reply_text: str) -> str:
    """
    综合云端 META 情绪与回复文本推断：
    - 云端已给出明确非 calm 的合法情绪时直接沿用；
    - 云端缺失、非法或固定为 calm 时，回退到本地文本启发式推断。
    """
    norm = meta_emotion.strip().lower() if isinstance(meta_emotion, str) else ""
    if norm in VALID_EMOTIONS and norm != "calm":
        return norm
    inferred = infer_emotion_from_text(reply_text)
    return inferred if inferred in VALID_EMOTIONS else "calm"


# =====================================================================
# 切句与 TTS 文本清洗
# =====================================================================

_HARD = frozenset("。！？!?；;…\n")
_SOFT = frozenset("，,、：:")
_CLOSERS = frozenset("」』”’）)】》\"'～~")
_LEAD_STRIP = "".join(_CLOSERS | _HARD | _SOFT) + " \t\r\n."
_BRACKETS_RE = re.compile(r"（[^（）]*）|\([^()]*\)|\*[^*]*\*|【[^【】]*】|\[[^\[\]]*\]")
# 被标点切句截断在句尾/句首的残缺颜文字或未闭合括号片段，如 "(・_・;"、"（>_<"
_DANGLING_OPEN_KAOMOJI_RE = re.compile(r"[\(（][^\u4e00-\u9fffA-Za-z0-9\)]*$")
_DANGLING_CLOSE_KAOMOJI_RE = re.compile(r"^[^\u4e00-\u9fffA-Za-z0-9\(]*[\)）]")
# 常见无括号颜文字（含日文/拉丁/符号表情）
_KAOMOJI_RE = re.compile(
    r"(?:"
    r"[\(\（]?[><^T;；°・•oO0*≧≦▽∀ωД皿益╯╰ノづっ]+"
    r"[_\.\-ωoO0▽∀Д皿益\s]{1,3}"
    r"[><^T;；°・•oO0*≧≦▽∀ωД皿益╯╰ノづっ]+"
    r"[\)\）;；]*"
    r"|"
    r"(?<![A-Za-z])(?:QAQ|QvQ|qwq|QwQ|TAT|TvT|Orz|orz)(?![A-Za-z])"
    r"|"
    r"[:;8=][-^']?[)D(\[\]P/\\|]"
    r"|"
    r"/{2,}"
    r")"
)
# Emoji、装饰符号、变体选择符、零宽字符、片假名中点等 GPT-SoVITS 不应朗读或 GBK 无法编码的符号
_EMOJI_AND_SYMBOLS_RE = re.compile(
    "["
    "\U0001F000-\U0001FFFF"
    "\U00002600-\U000027BF"
    "\U00002300-\U000023FF"
    "\U00002B00-\U00002BFF"
    "\U0000FE00-\U0000FE0F"
    "\u200d\u200b\u200c\ufeff\u20e3"
    "\u30fb★☆♥♡♪♫♩♬✦✧❀✿❁❃♡❤❥❣"
    "]+"
)
# 允许保留的标点（中文标点 + 常用英文标点）
_TTS_KEEP_PUNCT = frozenset("。，、！？；：“”‘’《》……—～,.!?;:'\"-~()（） ")


def _speech_len(s: str) -> int:
    return sum(1 for ch in s if ch.isalnum())


def _is_gbk_encodable(ch: str) -> bool:
    try:
        ch.encode("gbk")
        return True
    except UnicodeEncodeError:
        return False


def sanitize_for_tts(text: str, strip_brackets: bool = True) -> str:
    """
    清洗送往本地 GPT-SoVITS 的文本：
    - 可选移除括号/星号动作描写与被切句截断的残缺颜文字；
    - 移除颜文字、Emoji、装饰符号；
    - 保留中文、英文字母、数字及常用中英文标点；
    - 过滤所有 GBK 无法编码的字符（如 \\u30fb），避免 Windows 下 GPT-SoVITS HTTP 400；
    - 合并空白；仅当完全无可读字符时返回空串。
    """
    if not isinstance(text, str) or not text:
        return ""
    s = text
    if strip_brackets:
        # 循环剥离，兼容嵌套括号
        for _ in range(3):
            nxt = _BRACKETS_RE.sub("", s)
            if nxt == s:
                break
            s = nxt
        s = _DANGLING_OPEN_KAOMOJI_RE.sub("", s)
        s = _DANGLING_CLOSE_KAOMOJI_RE.sub("", s)

    s = _EMOJI_AND_SYMBOLS_RE.sub("", s)
    s = _KAOMOJI_RE.sub("", s)

    # 逐字符过滤：仅保留可读字母数字或允许标点，且必须能被 GBK 编码
    chars: list[str] = []
    for ch in s:
        if ord(ch) < 32:
            if ch in ("\t", "\n", "\r"):
                chars.append(" ")
            continue
        if not _is_gbk_encodable(ch):
            continue
        if ch.isalnum() or ch in _TTS_KEEP_PUNCT:
            chars.append(ch)

    cleaned = "".join(chars)
    # 清理残余孤立的未闭合括号或颜文字留下的尾部孤立分号
    cleaned = re.sub(r"\s+[\(（;；]+$", "", cleaned)
    cleaned = re.sub(r"^[\)）;；]+\s+", "", cleaned)
    cleaned = " ".join(cleaned.split()).strip()
    return cleaned if _speech_len(cleaned) else ""


def clean_for_tts(text: str, strip_brackets: bool = True) -> str:
    """去掉动作描写、颜文字与 GBK 不可编码符号，合并空白；无可读字符返回空串。"""
    return sanitize_for_tts(text, strip_brackets=strip_brackets)


class SentenceSplitter:
    """流式按标点切句：首句尽快送 TTS，过短片段与下一句合并。"""

    def __init__(self, min_chars: int = 4, soft_max_chars: int = 40, hard_max_chars: int = 90, **_ignored: Any):
        self.min_chars = max(1, int(min_chars))
        self.soft_max_chars = max(self.min_chars, int(soft_max_chars))
        self.hard_max_chars = max(self.soft_max_chars, int(hard_max_chars))
        self._buf = ""

    def feed(self, text: str) -> list[str]:
        if text:
            self._buf += text
        return self._drain()

    def flush(self) -> list[str]:
        out = self._drain()
        rest = self._buf.strip().lstrip(_LEAD_STRIP)
        self._buf = ""
        if _speech_len(rest):
            out.append(rest)
        return out

    def _drain(self) -> list[str]:
        out: list[str] = []
        while True:
            cut = self._find_cut()
            if cut is None:
                return out
            piece, self._buf = self._buf[:cut], self._buf[cut:]
            piece = piece.strip().lstrip(_LEAD_STRIP)
            if _speech_len(piece):
                out.append(piece)

    def _find_cut(self) -> Optional[int]:
        buf = self._buf
        n = len(buf)
        i = 0
        paren_depth = 0
        while i < n:
            ch = buf[i]
            if ch in "(（":
                paren_depth += 1
                i += 1
                continue
            if ch in ")）" and paren_depth > 0:
                paren_depth -= 1
                i += 1
                continue
            hard = (
                paren_depth == 0
                and (ch in _HARD or (ch == "." and i + 1 < n and buf[i + 1].isspace()))
            )
            if hard:
                j = i + 1
                while j < n and (buf[j] in _HARD or buf[j] in _CLOSERS or buf[j] == "."):
                    j += 1
                if _speech_len(buf[:j]) >= self.min_chars:
                    return j
                i = j
                continue
            i += 1
        if n >= self.soft_max_chars:
            k = max((buf.rfind(c) for c in _SOFT), default=-1)
            if k > 0 and _speech_len(buf[:k + 1]) >= self.min_chars:
                return k + 1
            if n >= self.hard_max_chars:
                return self.hard_max_chars
        return None


# =====================================================================
# HTTP 小工具（标准库，无额外依赖）
# =====================================================================

_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_DEFAULT_OPENER = urllib.request.build_opener()


def http_request(
    url: str,
    *,
    method: str = "GET",
    body: Optional[bytes] = None,
    headers: Optional[Mapping[str, str]] = None,
    timeout: float = 30.0,
    use_proxy: bool = True,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=body, method=method, headers=dict(headers or {}))
    opener = _DEFAULT_OPENER if use_proxy else _NO_PROXY_OPENER
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in (exc.headers or {}).items()}, exc.read() or b""


def encode_multipart(fields: Mapping[str, str], files: Mapping[str, tuple[str, bytes, str]]) -> tuple[bytes, str]:
    boundary = "----pet" + uuid.uuid4().hex
    parts: list[bytes] = []
    for name, value in fields.items():
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode("utf-8")
        )
    for name, (filename, data, ctype) in files.items():
        parts.append(
            (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"; filename=\"{filename}\"\r\n"
             f"Content-Type: {ctype}\r\n\r\n").encode("utf-8") + data + b"\r\n"
        )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


# =====================================================================
# ASR 适配器（抽象 + 注册表，配置驱动）
# =====================================================================

class ASRSession(abc.ABC):
    """一次说话对应一个会话：VAD start 时创建，边说边 feed，VAD end 时 finish。"""

    @abc.abstractmethod
    def feed(self, pcm: bytes) -> None: ...

    @abc.abstractmethod
    async def finish(self) -> str: ...

    def abort(self) -> None:
        pass


class ASRAdapter(abc.ABC):
    supports_streaming: bool = False

    def __init__(self, cfg: Mapping[str, Any], sample_rate: int) -> None:
        self.cfg = dict(cfg)
        self.sample_rate = sample_rate

    @abc.abstractmethod
    def start_session(self) -> ASRSession: ...

    def prewarm(self) -> None:
        """可选：VAD 检测到开口时提前预热连接，减少 finish() 时的握手延迟。"""
        return None


ASR_REGISTRY: dict[str, type[ASRAdapter]] = {}


def register_asr(*names: str) -> Callable[[type[ASRAdapter]], type[ASRAdapter]]:
    def deco(cls: type[ASRAdapter]) -> type[ASRAdapter]:
        for n in names:
            ASR_REGISTRY[n] = cls
        return cls
    return deco


def create_asr(asr_cfg: Mapping[str, Any], sample_rate: int) -> ASRAdapter:
    provider = str(asr_cfg.get("provider", "")).strip()
    cls = ASR_REGISTRY.get(provider)
    if cls is None:
        raise ConfigError(f"unknown asr.provider {provider!r}; available: {sorted(ASR_REGISTRY)}")
    sub = asr_cfg.get(provider) or {}
    if not isinstance(sub, Mapping):
        raise ConfigError(f"asr.{provider} must be an object")
    return cls(sub, sample_rate)


class BufferedASRSession(ASRSession):
    """给“整段识别”类 API 用：缓存整段音频，finish 时一次提交。"""

    def __init__(self, transcribe: Callable[[bytes], Any]) -> None:
        self._chunks: list[bytes] = []
        self._transcribe = transcribe
        self._aborted = False

    def feed(self, pcm: bytes) -> None:
        if pcm and not self._aborted:
            self._chunks.append(pcm)

    async def finish(self) -> str:
        if self._aborted:
            return ""
        return await self._transcribe(b"".join(self._chunks))

    def abort(self) -> None:
        self._aborted = True
        self._chunks.clear()


@register_asr("mock")
class MockASR(ASRAdapter):
    """离线调试：固定返回 cfg.text。"""

    def start_session(self) -> ASRSession:
        async def _t(pcm: bytes) -> str:
            return str(self.cfg.get("text", "")) if pcm else ""
        return BufferedASRSession(_t)


@register_asr("openai_compatible", "siliconflow")
class OpenAICompatibleASR(ASRAdapter):
    """
    OpenAI 兼容 /audio/transcriptions（multipart）。默认指向硅基流动免费的
    FunAudioLLM/SenseVoiceSmall；也可换 Groq whisper 等任意兼容服务。
    支持 keep-alive 连接复用与 VAD start 预热连接，降低每次识别的 TCP+TLS 握手延迟。
    """

    supports_streaming: bool = False

    def __init__(self, cfg: Mapping[str, Any], sample_rate: int) -> None:
        super().__init__(cfg, sample_rate)
        self.base_url = str(cfg.get("base_url") or "https://api.siliconflow.cn/v1").rstrip("/")
        self.model = str(cfg.get("model") or "FunAudioLLM/SenseVoiceSmall")
        self.language = cfg.get("language") or ""
        self.timeout = float(cfg.get("timeout", 8.0))
        self.use_proxy = bool(cfg.get("use_system_proxy", False))
        self.keep_alive = bool(cfg.get("keep_alive", True))
        self.keep_alive_idle_sec = float(cfg.get("keep_alive_idle_sec", 25.0))
        self.api_key = resolve_secret(cfg, "api_key", "api_key_env", required=True, what="asr api key")
        self._parsed = urllib.parse.urlsplit(f"{self.base_url}/audio/transcriptions")
        self._conn_lock = threading.Lock()
        self._conn: Optional[http.client.HTTPConnection] = None
        self._conn_last_used: float = 0.0
        self.last_stage_ms: dict[str, Any] = {}

    def start_session(self) -> ASRSession:
        return BufferedASRSession(self.transcribe)

    def _can_keep_alive(self) -> bool:
        return self.keep_alive and not self.use_proxy and self._parsed.scheme in ("http", "https")

    def _is_conn_stale(self) -> bool:
        if self._conn is None or self._conn.sock is None:
            return True
        if self.keep_alive_idle_sec > 0 and self._conn_last_used > 0:
            return (time.monotonic() - self._conn_last_used) >= self.keep_alive_idle_sec
        return False

    def _get_or_create_conn(self) -> tuple[http.client.HTTPConnection, bool]:
        if not self._is_conn_stale():
            assert self._conn is not None
            return self._conn, True
        self._close_conn()
        host = self._parsed.hostname or ""
        port = self._parsed.port
        if self._parsed.scheme == "https":
            conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                host,
                port or 443,
                timeout=self.timeout,
                context=ssl.create_default_context(),
            )
        else:
            conn = http.client.HTTPConnection(host, port or 80, timeout=self.timeout)
        self._conn = conn
        return conn, False

    def _close_conn(self) -> None:
        if self._conn is not None:
            with contextlib.suppress(Exception):
                self._conn.close()
            self._conn = None
        self._conn_last_used = 0.0

    def prewarm(self) -> None:
        """在 VAD start 时后台提前建立 TCP+TLS 连接（仅直连 keep-alive 启用时）。"""
        if not self._can_keep_alive():
            return

        def _warm() -> None:
            if not self._conn_lock.acquire(blocking=False):
                return
            try:
                if not self._is_conn_stale():
                    return
                conn, _reused = self._get_or_create_conn()
                if conn.sock is None:
                    conn.connect()
                self._conn_last_used = time.monotonic()
            except Exception:
                self._close_conn()
            finally:
                self._conn_lock.release()

        threading.Thread(target=_warm, name="asr-prewarm", daemon=True).start()

    def _post_keep_alive(self, body: bytes, headers: Mapping[str, str]) -> tuple[int, bytes]:
        path = self._parsed.path or "/"
        if self._parsed.query:
            path = f"{path}?{self._parsed.query}"
        req_headers = dict(headers)
        req_headers["Connection"] = "keep-alive"
        req_headers["Content-Length"] = str(len(body))
        t_total = time.perf_counter()
        with self._conn_lock:
            last_exc: Optional[Exception] = None
            for attempt in range(2):
                connect_ms = 0.0
                reused = False
                try:
                    conn, reused = self._get_or_create_conn()
                    if conn.sock is None:
                        t_conn = time.perf_counter()
                        conn.connect()
                        connect_ms = (time.perf_counter() - t_conn) * 1000.0
                    t_req = time.perf_counter()
                    conn.request("POST", path, body=body, headers=req_headers)
                    resp = conn.getresponse()
                    data = resp.read()
                    request_ms = (time.perf_counter() - t_req) * 1000.0
                    status = resp.status
                    if resp.will_close:
                        self._close_conn()
                    else:
                        self._conn_last_used = time.monotonic()
                    self.last_stage_ms = {
                        "direct": True,
                        "reused": reused,
                        "connect_ms": round(connect_ms, 2),
                        "request_ms": round(request_ms, 2),
                        "total_ms": round((time.perf_counter() - t_total) * 1000.0, 2),
                        "attempts": attempt + 1,
                    }
                    return status, data
                except (TimeoutError,) as exc:
                    # 超时绝不翻倍重试，立即向上抛出触发快速兜底提示
                    self._close_conn()
                    self.last_stage_ms = {
                        "direct": True,
                        "reused": reused,
                        "connect_ms": round(connect_ms, 2),
                        "total_ms": round((time.perf_counter() - t_total) * 1000.0, 2),
                        "error": "timeout",
                    }
                    raise exc
                except (
                    http.client.RemoteDisconnected,
                    http.client.BadStatusLine,
                    ConnectionResetError,
                    BrokenPipeError,
                ) as exc:
                    last_exc = exc
                    self._close_conn()
                    if attempt == 0:
                        continue
                    raise
                except (http.client.HTTPException, OSError) as exc:
                    self._close_conn()
                    raise exc
            assert last_exc is not None
            raise last_exc

    async def transcribe(self, pcm: bytes) -> str:
        if not pcm:
            return ""
        wav = pcm_to_wav(pcm, self.sample_rate)
        fields = {"model": self.model}
        if self.language:
            fields["language"] = str(self.language)
        body, ctype = encode_multipart(fields, {"file": ("speech.wav", wav, "audio/wav")})
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": ctype}
        if self._can_keep_alive():
            status, data = await asyncio.to_thread(self._post_keep_alive, body, headers)
        else:
            status, _h, data = await asyncio.to_thread(
                http_request, f"{self.base_url}/audio/transcriptions",
                method="POST", body=body, headers=headers, timeout=self.timeout, use_proxy=self.use_proxy,
            )
        if status != 200:
            raise RuntimeError(f"asr http {status}: {data[:200]!r}")
        try:
            return str(json.loads(data.decode("utf-8")).get("text", "")).strip()
        except (ValueError, AttributeError) as exc:
            raise RuntimeError(f"asr bad response: {data[:200]!r}") from exc


@register_asr("dashscope")
class DashScopeRealtimeASR(ASRAdapter):
    """阿里云百炼 paraformer-realtime 系列（WebSocket 双工流式，边说边传）。"""

    supports_streaming: bool = True

    def __init__(self, cfg: Mapping[str, Any], sample_rate: int) -> None:
        super().__init__(cfg, sample_rate)
        self.url = str(cfg.get("url") or "wss://dashscope.aliyuncs.com/api-ws/v1/inference")
        self.model = str(cfg.get("model") or "paraformer-realtime-v2")
        self.timeout = float(cfg.get("timeout", 15.0))
        self.extra_params = dict(cfg.get("parameters") or {})
        self.api_key = resolve_secret(cfg, "api_key", "api_key_env", required=True, what="dashscope api key")

    def start_session(self) -> ASRSession:
        return _DashScopeSession(self)


class _DashScopeSession(ASRSession):
    def __init__(self, a: DashScopeRealtimeASR) -> None:
        self.a = a
        self._q: asyncio.Queue[Optional[bytes]] = asyncio.Queue()
        self._task = asyncio.get_running_loop().create_task(self._run())

    def feed(self, pcm: bytes) -> None:
        if pcm:
            self._q.put_nowait(pcm)

    async def finish(self) -> str:
        self._q.put_nowait(None)
        return await asyncio.wait_for(self._task, self.a.timeout)

    def abort(self) -> None:
        self._task.cancel()

    async def _run(self) -> str:
        a = self.a
        task_id = uuid.uuid4().hex
        run_task = {
            "header": {"action": "run-task", "task_id": task_id, "streaming": "duplex"},
            "payload": {
                "task_group": "audio", "task": "asr", "function": "recognition", "model": a.model,
                "parameters": {"format": "pcm", "sample_rate": a.sample_rate, **a.extra_params},
                "input": {},
            },
        }
        finish_task = {
            "header": {"action": "finish-task", "task_id": task_id, "streaming": "duplex"},
            "payload": {"input": {}},
        }
        kwargs = {_WS_HEADER_KW: {"Authorization": f"bearer {a.api_key}"},
                  "open_timeout": a.timeout, "max_size": 1 << 20}
        async with ws_connect(a.url, **kwargs) as ws:
            await ws.send(json.dumps(run_task))
            while True:
                msg = json.loads(await asyncio.wait_for(ws.recv(), a.timeout))
                ev = msg.get("header", {}).get("event")
                if ev == "task-started":
                    break
                if ev == "task-failed":
                    raise RuntimeError(f"dashscope: {msg.get('header', {}).get('error_message')}")

            async def sender() -> None:
                while True:
                    chunk = await self._q.get()
                    if chunk is None:
                        break
                    await ws.send(chunk)
                await ws.send(json.dumps(finish_task))

            st = asyncio.create_task(sender())
            finals: list[str] = []
            pending = ""
            try:
                async for raw in ws:
                    if isinstance(raw, bytes):
                        continue
                    msg = json.loads(raw)
                    ev = msg.get("header", {}).get("event")
                    if ev == "result-generated":
                        sent = msg.get("payload", {}).get("output", {}).get("sentence", {}) or {}
                        if sent.get("heartbeat"):
                            continue
                        if sent.get("sentence_end"):
                            finals.append(str(sent.get("text", "")))
                            pending = ""
                        else:
                            pending = str(sent.get("text", ""))
                    elif ev == "task-finished":
                        break
                    elif ev == "task-failed":
                        raise RuntimeError(f"dashscope: {msg.get('header', {}).get('error_message')}")
            finally:
                st.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await st
            return ("".join(finals) + pending).strip()


# =====================================================================
# 云端对接桥 WebSocket 客户端（协议见 bridge_server.py）
# =====================================================================

class BridgeError(Exception):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message


class BridgeAuthError(BridgeError):
    pass


WS_CLOSE_UNAUTHORIZED = 4401


class BridgeClient:
    def __init__(
        self,
        url: str,
        token: str,
        session_id: str = "default",
        connect_timeout: float = 10.0,
        reply_timeout: float = 90.0,
    ) -> None:
        self.url = url
        self._token = token
        self.session_id = session_id
        self.connect_timeout = connect_timeout
        self.reply_timeout = reply_timeout
        self._ws: Any = None
        self._reader: Optional[asyncio.Task[None]] = None
        self._queue: Optional[asyncio.Queue[dict[str, Any]]] = None
        self._lock: Optional[asyncio.Lock] = None

    def __repr__(self) -> str:  # 不泄露 token
        return f"BridgeClient(url={self.url!r}, session_id={self.session_id!r})"

    @property
    def connected(self) -> bool:
        return self._ws is not None and self._reader is not None and not self._reader.done()

    async def connect(self) -> None:
        if self.connected:
            return
        await self._reset()
        headers = {"Authorization": f"Bearer {self._token}"} if self._token else {}
        kwargs = {_WS_HEADER_KW: headers, "open_timeout": self.connect_timeout,
                  "ping_interval": None, "max_size": 1 << 20}
        self._ws = await ws_connect(self.url, **kwargs)
        self._queue = asyncio.Queue()
        self._reader = asyncio.create_task(self._read_loop(self._ws, self._queue))
        log.info("bridge connected %s (session_id=%s)", self.url, self.session_id)

    async def close(self) -> None:
        await self._reset()

    async def _reset(self) -> None:
        ws, reader = self._ws, self._reader
        self._ws = self._reader = None
        if reader is not None and not reader.done():
            reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await reader
        if ws is not None:
            with contextlib.suppress(Exception):
                await ws.close()

    @staticmethod
    async def _read_loop(ws: Any, q: asyncio.Queue[dict[str, Any]]) -> None:
        try:
            async for raw in ws:
                if isinstance(raw, bytes):
                    continue
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                t = msg.get("type")
                if t == "ping":  # 应用层心跳，必须回 pong 否则 45s 后被踢
                    with contextlib.suppress(Exception):
                        await ws.send(json.dumps({"type": "pong"}))
                elif t in ("delta", "done", "error"):
                    q.put_nowait(msg)
        except ConnectionClosed:
            pass
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("bridge reader crashed")
        finally:
            q.put_nowait({"type": "_closed", "code": getattr(ws, "close_code", None)})

    def _get_lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    async def chat(self, text: str) -> AsyncIterator[dict[str, Any]]:
        """
        发送一句话，产出 {"type":"delta","text"} ...，最后 {"type":"done","emotion","action"}。
        中途放弃（aclose/取消）时后台排空本轮剩余帧，保证下一轮不串话。
        """
        lock = self._get_lock()
        await lock.acquire()
        finished = False
        q: Optional[asyncio.Queue[dict[str, Any]]] = None
        try:
            await self.connect()
            q = self._queue
            assert q is not None
            while not q.empty():
                stale = q.get_nowait()
                st = stale.get("type")
                if (st == "error" and stale.get("code") == "unauthorized") or (
                        st == "_closed" and stale.get("code") == WS_CLOSE_UNAUTHORIZED):
                    finished = True
                    await self._reset()
                    raise BridgeAuthError("unauthorized", "invalid or missing auth token")
                if st == "_closed":
                    finished = True
                    await self._reset()
                    raise BridgeError("closed", "connection closed")
            try:
                log.info("bridge chat send session_id=%s", self.session_id)
                await self._ws.send(json.dumps(
                    {"type": "chat", "text": text, "session_id": self.session_id}, ensure_ascii=False))
            except ConnectionClosed as exc:
                finished = True
                rcvd = getattr(exc, "rcvd", None)
                await self._reset()
                if getattr(rcvd, "code", None) == WS_CLOSE_UNAUTHORIZED:
                    raise BridgeAuthError("unauthorized", "closed with 4401") from exc
                raise BridgeError("closed", str(exc)) from exc
            while True:
                try:
                    msg = await asyncio.wait_for(q.get(), self.reply_timeout)
                except asyncio.TimeoutError:
                    finished = True
                    await self._reset()
                    raise BridgeError("timeout", "reply timeout") from None
                t = msg.get("type")
                if t == "delta":
                    piece = msg.get("text")
                    if isinstance(piece, str) and piece:
                        yield {"type": "delta", "text": piece}
                elif t == "done":
                    finished = True
                    out_done: dict[str, Any] = {
                        "type": "done",
                        "emotion": msg.get("emotion"),
                        "action": msg.get("action"),
                    }
                    skill_meta = msg.get("skill") or msg.get("skill_call")
                    if isinstance(skill_meta, dict):
                        out_done["skill"] = skill_meta
                    yield out_done
                    return
                elif t == "error":
                    finished = True
                    code = str(msg.get("code", "error"))
                    if code == "unauthorized":
                        await self._reset()
                        raise BridgeAuthError(code, str(msg.get("message", "")))
                    raise BridgeError(code, str(msg.get("message", "")))
                elif t == "_closed":
                    finished = True
                    await self._reset()
                    if msg.get("code") == WS_CLOSE_UNAUTHORIZED:
                        raise BridgeAuthError("unauthorized", "closed with 4401")
                    raise BridgeError("closed", f"connection closed code={msg.get('code')}")
        except BaseException:
            if q is None or self._ws is None:
                finished = True
            raise
        finally:
            if finished or q is None or self._ws is None:
                lock.release()
            else:
                asyncio.get_running_loop().create_task(self._drain_then_release(q, lock))

    async def _drain_then_release(self, q: asyncio.Queue[dict[str, Any]], lock: asyncio.Lock) -> None:
        try:
            while True:
                msg = await asyncio.wait_for(q.get(), self.reply_timeout)
                if msg.get("type") in ("done", "error", "_closed"):
                    if msg.get("type") == "_closed":
                        await self._reset()
                    return
        except (asyncio.TimeoutError, asyncio.CancelledError):
            await self._reset()
        finally:
            lock.release()


class DeepSeekClient:
    """
    DeepSeek（OpenAI 兼容 /chat/completions）直连流式客户端（纯标准库实现）。
    与 BridgeClient 保持一致的 chat(text) 事件流接口：
      - {"type": "delta", "text": "..."}
      - {"type": "done", "emotion": "...", "action": None}
    安全红线：api_key 仅存于内存与用户 config.json，__repr__ 与日志绝不输出密钥。
    """

    DEFAULT_PERSONA = "你是小鱼儿，主人贴心又活泼的桌面宠物助手。回复自然简短，适合语音朗读。"

    def __init__(
        self,
        *,
        base_url: str = "https://api.deepseek.com/v1",
        api_key: str = "",
        model: str = "deepseek-chat",
        persona_prompt: str = "",
        timeout: float = 30.0,
        max_history: int = 16,
        use_proxy: bool = False,
    ) -> None:
        self.base_url = (base_url or "https://api.deepseek.com/v1").strip().rstrip("/")
        self._api_key = (api_key or "").strip()
        self.model = (model or "deepseek-chat").strip()
        self.persona_prompt = (persona_prompt or "").strip() or self.DEFAULT_PERSONA
        self.timeout = max(3.0, float(timeout))
        self.max_history = max(0, int(max_history))
        self.use_proxy = bool(use_proxy)
        self._history: list[dict[str, str]] = []
        self._lock: Optional[asyncio.Lock] = None

    def __repr__(self) -> str:
        return f"DeepSeekClient(base_url={self.base_url!r}, model={self.model!r})"

    async def connect(self) -> None:
        return None

    async def close(self) -> None:
        return None

    def _get_lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def _build_messages(self, user_text: str) -> list[dict[str, str]]:
        msgs: list[dict[str, str]] = [{"role": "system", "content": self.persona_prompt}]
        if self.max_history > 0 and self._history:
            msgs.extend(self._history[-self.max_history:])
        msgs.append({"role": "user", "content": user_text})
        return msgs

    def _endpoint_url(self) -> str:
        if self.base_url.endswith("/chat/completions"):
            return self.base_url
        return f"{self.base_url}/chat/completions"

    def _stream_http_sync(
        self,
        messages: list[dict[str, str]],
        loop: asyncio.AbstractEventLoop,
        q: asyncio.Queue[dict[str, Any]],
        cancel_evt: threading.Event,
    ) -> None:
        url = self._endpoint_url()
        payload = json.dumps(
            {
                "model": self.model,
                "messages": messages,
                "stream": True,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "Authorization": f"Bearer {self._api_key}",
        }
        req = urllib.request.Request(url, data=payload, method="POST", headers=headers)
        opener = _DEFAULT_OPENER if self.use_proxy else _NO_PROXY_OPENER
        try:
            with opener.open(req, timeout=self.timeout) as resp:
                ctype = str(resp.headers.get("Content-Type", "")).lower()
                if "text/event-stream" not in ctype and "application/json" in ctype:
                    raw = resp.read().decode("utf-8", errors="replace")
                    parsed = json.loads(raw)
                    choices = parsed.get("choices") or []
                    content = ""
                    if choices and isinstance(choices[0], Mapping):
                        msg_obj = choices[0].get("message") or {}
                        if isinstance(msg_obj, Mapping):
                            content = str(msg_obj.get("content") or "")
                    if content:
                        loop.call_soon_threadsafe(q.put_nowait, {"type": "delta", "text": content})
                    loop.call_soon_threadsafe(q.put_nowait, {"type": "_eof"})
                    return

                for raw_line in resp:
                    if cancel_evt.is_set():
                        return
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line or line.startswith(":"):
                        continue
                    if not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data_str)
                    except ValueError:
                        continue
                    choices = chunk.get("choices")
                    if not isinstance(choices, list) or not choices:
                        continue
                    delta = choices[0].get("delta") if isinstance(choices[0], Mapping) else None
                    if isinstance(delta, Mapping):
                        piece = delta.get("content")
                        if isinstance(piece, str) and piece:
                            loop.call_soon_threadsafe(q.put_nowait, {"type": "delta", "text": piece})
                loop.call_soon_threadsafe(q.put_nowait, {"type": "_eof"})
        except urllib.error.HTTPError as exc:
            body_preview = ""
            with contextlib.suppress(Exception):
                body_preview = exc.read(256).decode("utf-8", errors="replace")
            safe_msg = f"http {exc.code}: {body_preview}"
            if self._api_key:
                safe_msg = safe_msg.replace(self._api_key, "[REDACTED]")
            loop.call_soon_threadsafe(
                q.put_nowait,
                {"type": "_error", "code": "http_error", "message": safe_msg},
            )
        except Exception as exc:
            safe_msg = f"{type(exc).__name__}: {exc}"
            if self._api_key:
                safe_msg = safe_msg.replace(self._api_key, "[REDACTED]")
            loop.call_soon_threadsafe(
                q.put_nowait,
                {"type": "_error", "code": "network_error", "message": safe_msg},
            )

    async def chat(self, text: str) -> AsyncIterator[dict[str, Any]]:
        if not self._api_key:
            raise BridgeAuthError("unauthorized", "deepseek api_key is not configured")
        user_text = (text or "").strip()
        if not user_text:
            yield {"type": "done", "emotion": "calm", "action": None}
            return

        lock = self._get_lock()
        await lock.acquire()
        cancel_evt = threading.Event()
        try:
            loop = asyncio.get_running_loop()
            q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
            messages = self._build_messages(user_text)
            log.info("deepseek chat send model=%s base_url=%s", self.model, self.base_url)
            worker = asyncio.to_thread(self._stream_http_sync, messages, loop, q, cancel_evt)
            worker_task = asyncio.create_task(worker)
            reply_parts: list[str] = []
            try:
                while True:
                    ev = await asyncio.wait_for(q.get(), timeout=self.timeout + 5.0)
                    ev_type = ev.get("type")
                    if ev_type == "delta":
                        piece = ev.get("text", "")
                        if piece:
                            reply_parts.append(piece)
                            yield {"type": "delta", "text": piece}
                    elif ev_type == "_eof":
                        break
                    elif ev_type == "_error":
                        code = str(ev.get("code") or "error")
                        msg = str(ev.get("message") or "")
                        if "401" in msg or "403" in msg:
                            raise BridgeAuthError("unauthorized", msg)
                        raise BridgeError(code, msg)
            except asyncio.TimeoutError:
                cancel_evt.set()
                raise BridgeError("timeout", "deepseek reply timeout") from None
            finally:
                cancel_evt.set()
                with contextlib.suppress(Exception):
                    await worker_task

            full_reply = "".join(reply_parts).strip()
            if full_reply and self.max_history > 0:
                self._history.append({"role": "user", "content": user_text})
                self._history.append({"role": "assistant", "content": full_reply})
                if len(self._history) > self.max_history * 2:
                    self._history = self._history[-(self.max_history * 2):]
            emotion = resolve_reply_emotion(None, full_reply)
            yield {"type": "done", "emotion": emotion, "action": None}
        finally:
            lock.release()


# =====================================================================
# TTS：本地 GPT-SoVITS HTTP API
# =====================================================================

class TTSError(Exception):
    pass


class GPTSoVITSClient:
    """
    api_v2.py（推荐）：POST /tts  JSON；切权重 GET /set_gpt_weights /set_sovits_weights
    api.py（v1）     ：POST /     JSON；切权重 POST /set_model
    只连本机，强制绕过系统代理。
    """

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:9880",
        api_version: str = "v2",
        ref_audio_path: str = "",
        prompt_text: str = "",
        prompt_lang: str = "zh",
        text_lang: str = "zh",
        gpt_weights: str = "",
        sovits_weights: str = "",
        params: Optional[Mapping[str, Any]] = None,
        timeout: float = 60.0,
        **_ignored: Any,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_version = api_version
        self.ref_audio_path = ref_audio_path
        self.prompt_text = prompt_text
        self.prompt_lang = prompt_lang
        self.text_lang = text_lang
        self.gpt_weights = gpt_weights
        self.sovits_weights = sovits_weights
        self.params = dict(params or {})
        self.timeout = float(timeout)

    def build_request(self, text: str) -> tuple[str, bytes]:
        if self.api_version == "v1":
            body = {
                "refer_wav_path": self.ref_audio_path, "prompt_text": self.prompt_text,
                "prompt_language": self.prompt_lang, "text": text, "text_language": self.text_lang,
                **self.params,
            }
            return f"{self.base_url}/", json.dumps(body, ensure_ascii=False).encode("utf-8")
        body = {
            "text": text, "text_lang": self.text_lang, "ref_audio_path": self.ref_audio_path,
            "prompt_text": self.prompt_text, "prompt_lang": self.prompt_lang,
            "media_type": "wav", "streaming_mode": False, **self.params,
        }
        return f"{self.base_url}/tts", json.dumps(body, ensure_ascii=False).encode("utf-8")

    def synthesize(self, text: str) -> bytes:
        safe_text = sanitize_for_tts(text, strip_brackets=False)
        if not safe_text:
            raise TTSError("empty text after TTS sanitization")
        url, body = self.build_request(safe_text)
        try:
            status, headers, data = http_request(
                url, method="POST", body=body, headers={"Content-Type": "application/json"},
                timeout=self.timeout, use_proxy=False,
            )
        except OSError as exc:
            raise TTSError(f"GPT-SoVITS unreachable at {self.base_url}: {exc}") from exc
        if status != 200 or "json" in headers.get("content-type", "") or not data.startswith(b"RIFF"):
            raise TTSError(f"GPT-SoVITS http {status}: {data[:200]!r}")
        return data

    async def synthesize_async(self, text: str) -> bytes:
        return await asyncio.to_thread(self.synthesize, text)

    def load_weights(self) -> None:
        if not (self.gpt_weights or self.sovits_weights):
            return
        if self.api_version == "v1":
            body = json.dumps({"gpt_model_path": self.gpt_weights,
                               "sovits_model_path": self.sovits_weights}).encode("utf-8")
            status, _h, data = http_request(f"{self.base_url}/set_model", method="POST", body=body,
                                            headers={"Content-Type": "application/json"},
                                            timeout=self.timeout, use_proxy=False)
            if status != 200:
                raise TTSError(f"set_model http {status}: {data[:200]!r}")
            return
        for ep, path in (("set_gpt_weights", self.gpt_weights), ("set_sovits_weights", self.sovits_weights)):
            if not path:
                continue
            url = f"{self.base_url}/{ep}?" + urllib.parse.urlencode({"weights_path": path})
            status, _h, data = http_request(url, timeout=self.timeout, use_proxy=False)
            if status != 200:
                raise TTSError(f"{ep} http {status}: {data[:200]!r}")


# =====================================================================
# 播放队列
# =====================================================================

class OutputBackend(abc.ABC):
    @abc.abstractmethod
    def play(self, samples: np.ndarray, sample_rate: int, stop_event: threading.Event,
             on_level: Optional[Callable[[float], None]]) -> None: ...

    def close(self) -> None:
        pass


class SoundDeviceBackend(OutputBackend):
    def __init__(self, device: Any = None, chunk_ms: int = 40) -> None:
        self.device = device
        self.chunk_ms = chunk_ms
        self._stream: Any = None
        self._key: Optional[tuple[int, int]] = None

    def play(self, samples, sample_rate, stop_event, on_level) -> None:
        import sounddevice as sd  # 惰性导入，测试环境无需安装

        ch = 1 if samples.ndim == 1 else samples.shape[1]
        if self._stream is None or self._key != (sample_rate, ch):
            self.close()
            self._stream = sd.OutputStream(samplerate=sample_rate, channels=ch, dtype="int16", device=self.device)
            self._stream.start()
            self._key = (sample_rate, ch)
        step = max(1, int(sample_rate * self.chunk_ms / 1000))
        for off in range(0, len(samples), step):
            if stop_event.is_set():
                with contextlib.suppress(Exception):
                    self._stream.abort()  # 丢弃已缓冲音频，立即静音
                self.close()
                return
            chunk = samples[off:off + step]
            if on_level is not None:
                on_level(min(1.0, frame_rms(np.ascontiguousarray(chunk).tobytes()) / 8000.0))
            self._stream.write(chunk.reshape(-1, ch))

    def close(self) -> None:
        if self._stream is not None:
            with contextlib.suppress(Exception):
                self._stream.close()
        self._stream = None
        self._key = None


class AudioPlayer:
    """后台线程顺序播放 wav；stop() 立即打断当前句并清空队列。"""

    def __init__(
        self,
        backend: OutputBackend,
        on_level: Optional[Callable[[float], None]] = None,
        on_idle: Optional[Callable[[], None]] = None,
    ) -> None:
        self.backend = backend
        self.on_level = on_level
        self.on_idle = on_idle
        self._q: queue.Queue[Optional[tuple[int, bytes]]] = queue.Queue()
        self._stop_evt = threading.Event()
        self._lock = threading.Lock()
        self._gen = 0
        self._busy = False
        self._thread: Optional[threading.Thread] = None

    def start(self) -> "AudioPlayer":
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="audio-player", daemon=True)
            self._thread.start()
        return self

    @property
    def is_playing(self) -> bool:
        return self._busy or not self._q.empty()

    def enqueue(self, wav: bytes) -> None:
        with self._lock:
            self._q.put((self._gen, wav))

    def stop(self) -> None:
        with self._lock:
            self._gen += 1
            while True:
                try:
                    item = self._q.get_nowait()
                except queue.Empty:
                    break
                if item is None:  # 保留关闭信号
                    self._q.put(None)
                    break
            self._stop_evt.set()

    def wait_idle(self, timeout: float = 10.0) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if not self.is_playing:
                return True
            time.sleep(0.01)
        return False

    def close(self) -> None:
        self.stop()
        if self._thread is not None:
            self._q.put(None)
            self._thread.join(timeout=3)
            self._thread = None
        self.backend.close()

    def _run(self) -> None:
        while True:
            item = self._q.get()
            if item is None:
                return
            gen, wav = item
            with self._lock:
                if gen != self._gen:
                    continue
                self._stop_evt.clear()
                self._busy = True
            try:
                samples, sr = decode_wav(wav)
                self.backend.play(samples, sr, self._stop_evt, self.on_level)
            except Exception:
                log.exception("playback failed")
            finally:
                self._busy = False
                if self.on_level is not None:
                    with contextlib.suppress(Exception):
                        self.on_level(0.0)
                if not self.is_playing and self.on_idle is not None:
                    with contextlib.suppress(Exception):
                        self.on_idle()


# =====================================================================
# 麦克风
# =====================================================================

class MicrophoneSource:
    def __init__(self, sample_rate: int = 16000, frame_samples: int = 480, device: Any = None,
                 max_queue: int = 300) -> None:
        self.sample_rate = sample_rate
        self.frame_samples = frame_samples
        self.device = device
        self.max_queue = max_queue

    async def frames(self, is_paused: Optional[Callable[[], bool]] = None) -> AsyncIterator[bytes]:
        if is_paused is not None and is_paused():
            return
        import sounddevice as sd

        loop = asyncio.get_running_loop()
        q: asyncio.Queue[bytes] = asyncio.Queue(maxsize=self.max_queue)

        def put(data: bytes) -> None:
            if q.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
            q.put_nowait(data)

        def callback(indata: Any, frames: int, time_info: Any, status: Any) -> None:
            if status:
                log.debug("mic status: %s", status)
            loop.call_soon_threadsafe(put, bytes(indata))

        with sd.RawInputStream(samplerate=self.sample_rate, blocksize=self.frame_samples, channels=1,
                               dtype="int16", device=self.device, callback=callback):
            log.info("microphone started (%d Hz)", self.sample_rate)
            while True:
                if is_paused is not None and is_paused():
                    log.info("microphone paused")
                    return
                try:
                    data = await asyncio.wait_for(q.get(), timeout=0.1)
                except asyncio.TimeoutError:
                    continue
                if is_paused is not None and is_paused():
                    log.info("microphone paused")
                    return
                yield data


# =====================================================================
# 编排
# =====================================================================

@dataclass(slots=True)
class TurnLatencyProfile:
    """单轮语音交互的全链路分阶段延迟记录（单位：ms）。"""

    vad_start_ts: float = 0.0
    vad_end_ts: float = 0.0
    vad_speech_ms: float = 0.0
    vad_silence_tail_ms: float = 0.0
    asr_ms: float = 0.0
    route_ms: float = 0.0
    path: str = "cloud"
    mode: str = ""
    skill_ms: float = 0.0
    local_done_ms: float = 0.0
    cloud_start_ms: float = 0.0
    bridge_first_delta_ms: float = 0.0
    bridge_done_ms: float = 0.0
    tts_first_ms: float = 0.0
    cue_ms: float = 0.0
    cue_mode: str = ""
    cue_cached: bool = False
    reaction_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "vad_speech_ms": round(self.vad_speech_ms, 2),
            "vad_silence_tail_ms": round(self.vad_silence_tail_ms, 2),
            "asr_ms": round(self.asr_ms, 2),
            "route_ms": round(self.route_ms, 3),
            "path": self.path,
            "mode": self.mode,
            "skill_ms": round(self.skill_ms, 2),
            "local_done_ms": round(self.local_done_ms, 2),
            "cloud_start_ms": round(self.cloud_start_ms, 2),
            "bridge_first_delta_ms": round(self.bridge_first_delta_ms, 2),
            "bridge_done_ms": round(self.bridge_done_ms, 2),
            "tts_first_ms": round(self.tts_first_ms, 2),
            "cue_ms": round(self.cue_ms, 2),
            "cue_mode": self.cue_mode,
            "cue_cached": self.cue_cached,
            "reaction_ms": round(self.reaction_ms, 2),
        }


_SPEAK_REQUIRED_SKILLS = frozenset({"tell_time", "system_info"})


class VoiceService:
    def __init__(
        self,
        *,
        asr: ASRAdapter,
        bridge: Optional[BridgeClient],
        deepseek: Optional[DeepSeekClient] = None,
        tts: Any,  # 需提供 async synthesize_async(text) -> wav bytes
        player: AudioPlayer,
        whitelist: AppWhitelist,
        vad: EnergyVAD,
        mode: Optional[str] = None,
        splitter_cfg: Optional[Mapping[str, Any]] = None,
        min_utterance_ms: float = 300.0,
        barge_in: bool = True,
        barge_in_boost: float = 2.0,
        barge_in_echo_ratio: float = 1.6,
        barge_in_echo_hold_ms: int = 210,
        text_echo_guard: bool = True,
        on_emotion: Optional[Callable[[str], None]] = None,
        on_state: Optional[Callable[[str], None]] = None,
        on_mic_paused: Optional[Callable[[bool], None]] = None,
        on_mode_change: Optional[Callable[[str], None]] = None,
        on_bubble: Optional[Callable[[str, str, bool], None]] = None,
        on_user_text: Optional[Callable[[str], None]] = None,
        on_reply_sentence: Optional[Callable[[str], None]] = None,
        on_action_result: Optional[Callable[[Any], None]] = None,
        skill_dispatcher: Optional[SkillDispatcher] = None,
        on_skill_result: Optional[Callable[[SkillResult], None]] = None,
        speak_skill_result: bool = True,
        local_router: Optional[LocalFastPathRouter] = None,
        event_feed: Optional[LocalEventFeed] = None,
        fast_path_enabled: bool = True,
        fast_path_cue_mode: str = "beep",
        parallel_cue: bool = True,
        cache_cue_audio: bool = True,
        cue_cache_max_entries: int = 64,
        config_path: Optional[str] = None,
        asr_timeout_sec: Optional[float] = None,
    ) -> None:
        self.asr = asr
        self.bridge = bridge
        self.deepseek = deepseek
        self.tts = tts
        self.player = player
        self.whitelist = whitelist
        self.vad = vad
        if mode is None:
            if deepseek is not None and bridge is None:
                self._mode = "deepseek"
            else:
                self._mode = "local" if bridge is None else "cloud"
        else:
            self._mode = normalize_service_mode(mode)
        self.splitter_cfg = dict(splitter_cfg or {})
        self.strip_brackets = bool(self.splitter_cfg.pop("strip_brackets", True))
        self.min_utterance_ms = float(min_utterance_ms)
        self.barge_in_enabled = barge_in
        self.barge_in_boost = float(barge_in_boost)
        self.text_echo_guard = bool(text_echo_guard)
        self.vad.echo_ratio = max(0.5, float(barge_in_echo_ratio))
        self.vad.echo_hold_frames = max(1, math.ceil(max(0, int(barge_in_echo_hold_ms)) / max(1, self.vad.frame_ms)))
        self.on_emotion = on_emotion
        self.on_state = on_state
        self.on_mic_paused = on_mic_paused
        self.on_mode_change = on_mode_change
        self.on_bubble = on_bubble
        self.on_user_text = on_user_text
        self.on_reply_sentence = on_reply_sentence
        self.on_action_result = on_action_result
        self.skill_dispatcher = skill_dispatcher
        self.on_skill_result = on_skill_result
        self.speak_skill_result = bool(speak_skill_result)
        self.fast_path_enabled = bool(fast_path_enabled)
        norm_cue = str(fast_path_cue_mode or "beep").strip().lower()
        self.fast_path_cue_mode = norm_cue if norm_cue in ("beep", "tts_parallel", "tts", "none") else "beep"
        self.parallel_cue = bool(parallel_cue)
        self.cue_cache: Optional[CueAudioCache] = (
            CueAudioCache(max_entries=cue_cache_max_entries) if cache_cue_audio else None
        )
        self.local_router: Optional[LocalFastPathRouter] = (
            local_router if local_router is not None
            else (LocalFastPathRouter(whitelist) if self.fast_path_enabled else None)
        )
        self.event_feed: LocalEventFeed = event_feed if event_feed is not None else LocalEventFeed()
        self._state = "idle"
        self._mic_paused = False
        self._mic_active_evt: Optional[asyncio.Event] = None
        self._replying = False
        self._gen = 0
        self._asr_session: Optional[ASRSession] = None
        self._task: Optional[asyncio.Task[Any]] = None
        self._confirm_tasks: set[asyncio.Task[Any]] = set()
        self._cue_tasks: set[asyncio.Task[Any]] = set()
        self._has_pending_confirm: Optional[Callable[[], bool]] = None
        self._resolve_pending_confirm: Optional[Callable[..., bool]] = None
        self._vad_start_ts: float = 0.0
        self.last_latency: Optional[dict[str, Any]] = None
        self.barge_in_count = 0
        self.stop_speech_count = 0
        self._recent_tts_texts: deque[tuple[float, str]] = deque(maxlen=16)
        self._utterance_during_playback: bool = False
        self.config_path: Optional[str] = os.path.abspath(config_path) if config_path else None
        self._config_sig: Optional[tuple[int, int]] = self._read_config_sig()
        self.asr_timeout_sec: Optional[float] = (
            float(asr_timeout_sec) if asr_timeout_sec is not None else None
        )
        prev_on_level = self.player.on_level

        def _handle_player_level(lv: float) -> None:
            self.vad.update_playback_level(lv)
            if prev_on_level is not None:
                prev_on_level(lv)

        self.player.on_level = _handle_player_level

        prev_on_idle = self.player.on_idle

        def _handle_player_idle() -> None:
            if prev_on_idle is not None:
                prev_on_idle()
            if not self._replying and not self.vad.in_speech and (self._task is None or self._task.done()):
                self._set_state("idle")

        self.player.on_idle = _handle_player_idle

        if self.skill_dispatcher is not None and self.skill_dispatcher.on_remember_open_app is None and self.config_path:
            self.skill_dispatcher.on_remember_open_app = self.persist_remember_open_app
        if self.skill_dispatcher is not None and self.skill_dispatcher.on_remember_type_text is None and self.config_path:
            self.skill_dispatcher.on_remember_type_text = self.persist_remember_type_text

    def set_confirm_channel(
        self,
        *,
        has_pending: Optional[Callable[[], bool]] = None,
        resolve_pending: Optional[Callable[..., bool]] = None,
    ) -> None:
        """绑定待确认敏感技能查询与语音批准/拒绝回调。"""
        self._has_pending_confirm = has_pending
        self._resolve_pending_confirm = resolve_pending

    def _invoke_resolve_confirm(self, approved: bool, remember: bool = False) -> bool:
        cb = self._resolve_pending_confirm
        if cb is None:
            return False
        try:
            return bool(cb(approved, remember))
        except TypeError:
            return bool(cb(approved))

    def persist_remember_open_app(self, app_name: str) -> bool:
        """将“以后直接打开”的单个应用持久化到 config.json 的 skills.auto_approve_open_apps。"""
        if not self.config_path or not isinstance(app_name, str) or not app_name.strip():
            return False
        canonical = app_name.strip()
        try:
            if os.path.isfile(self.config_path):
                with open(self.config_path, "r", encoding="utf-8") as f:
                    raw_cfg = json.load(f)
            else:
                raw_cfg = {}
            if not isinstance(raw_cfg, dict):
                raw_cfg = {}
            skills_node = raw_cfg.get("skills")
            if not isinstance(skills_node, dict):
                skills_node = {}
                raw_cfg["skills"] = skills_node
            existing = skills_node.get("auto_approve_open_apps")
            apps_list = [str(x).strip() for x in existing if isinstance(x, str) and x.strip()] if isinstance(existing, list) else []
            from whitelist import normalize_name as _norm_app_name
            canon_norm = _norm_app_name(canonical)
            if not any(_norm_app_name(x) == canon_norm for x in apps_list):
                apps_list.append(canonical)
            skills_node["auto_approve_open_apps"] = apps_list
            cfg_dir = os.path.dirname(self.config_path)
            if cfg_dir:
                os.makedirs(cfg_dir, exist_ok=True)
            tmp_path = f"{self.config_path}.tmp.{os.getpid()}.{int(time.time() * 1000)}"
            content = json.dumps(raw_cfg, ensure_ascii=False, indent=2) + "\n"
            with open(tmp_path, "w", encoding="utf-8") as f:
                f.write(content)
            try:
                os.replace(tmp_path, self.config_path)
            except OSError:
                with open(self.config_path, "w", encoding="utf-8") as f:
                    f.write(content)
                with contextlib.suppress(OSError):
                    os.unlink(tmp_path)
            self._config_sig = self._read_config_sig()
            log.info("persisted auto_approve_open_apps += %r in %s", canonical, self.config_path)
            return True
        except Exception as exc:
            log.warning("failed to persist auto_approve_open_apps (%r): %s", canonical, exc)
            return False

    def persist_remember_type_text(self) -> bool:
        """将“以后直接输入文字”的记住授权持久化到 config.json 的 skills.auto_approve_type_text。"""
        if not self.config_path:
            return False
        try:
            if os.path.isfile(self.config_path):
                with open(self.config_path, "r", encoding="utf-8") as f:
                    raw_cfg = json.load(f)
            else:
                raw_cfg = {}
            if not isinstance(raw_cfg, dict):
                raw_cfg = {}
            skills_node = raw_cfg.get("skills")
            if not isinstance(skills_node, dict):
                skills_node = {}
                raw_cfg["skills"] = skills_node
            skills_node["auto_approve_type_text"] = True
            cfg_dir = os.path.dirname(self.config_path)
            if cfg_dir:
                os.makedirs(cfg_dir, exist_ok=True)
            tmp_path = f"{self.config_path}.tmp.{os.getpid()}.{int(time.time() * 1000)}"
            content = json.dumps(raw_cfg, ensure_ascii=False, indent=2) + "\n"
            with open(tmp_path, "w", encoding="utf-8") as f:
                f.write(content)
            try:
                os.replace(tmp_path, self.config_path)
            except OSError:
                with open(self.config_path, "w", encoding="utf-8") as f:
                    f.write(content)
                with contextlib.suppress(OSError):
                    os.unlink(tmp_path)
            self._config_sig = self._read_config_sig()
            log.info("persisted auto_approve_type_text = True in %s", self.config_path)
            return True
        except Exception as exc:
            log.warning("failed to persist auto_approve_type_text: %s", exc)
            return False

    @staticmethod
    def _norm_echo_text(text: str) -> str:
        return re.sub(r"[\s，,。\.！!？\?、~～…·'\"“”‘’：:；;（）()\[\]【】]+", "", text or "").lower()

    def _record_spoken_text(self, text: str) -> None:
        norm = self._norm_echo_text(text)
        if norm:
            self._recent_tts_texts.append((time.monotonic(), norm))

    def _is_playback_echo_text(self, text: str) -> bool:
        """判断在播放期间 barge-in 识别到的文本是否为扬声器回声泄露（排除显式停止指令）。"""
        if not self.text_echo_guard or not text:
            return False
        if is_stop_speech_utterance(text):
            return False
        norm = self._norm_echo_text(text)
        if not norm or len(norm) > 28:
            return False
        now = time.monotonic()
        for ts, spoken in reversed(self._recent_tts_texts):
            if (now - ts) > 6.0:
                break
            if len(norm) >= 2 and norm in spoken:
                return True
        return False

    def _is_confirm_pending(self) -> bool:
        if self._has_pending_confirm is None:
            return False
        try:
            return bool(self._has_pending_confirm())
        except Exception:
            return False

    def _log_latency(self, prof: TurnLatencyProfile) -> None:
        if not prof.mode:
            prof.mode = self.mode
        data = prof.to_dict()
        self.last_latency = data
        log.info(
            "latency_profile mode=%s path=%s vad_speech_ms=%.1f vad_silence_ms=%.1f asr_ms=%.1f "
            "route_ms=%.3f skill_ms=%.1f local_done_ms=%.1f cloud_start_ms=%.1f "
            "bridge_first_ms=%.1f bridge_done_ms=%.1f tts_first_ms=%.1f "
            "cue_ms=%.1f cue_mode=%s cue_cached=%s reaction_ms=%.1f",
            data["mode"],
            data["path"],
            data["vad_speech_ms"],
            data["vad_silence_tail_ms"],
            data["asr_ms"],
            data["route_ms"],
            data["skill_ms"],
            data["local_done_ms"],
            data["cloud_start_ms"],
            data["bridge_first_delta_ms"],
            data["bridge_done_ms"],
            data["tts_first_ms"],
            data["cue_ms"],
            data["cue_mode"],
            data["cue_cached"],
            data["reaction_ms"],
        )

    def play_cue_beep(self, kind: str = "ok") -> float:
        """立即播放本地缓存短提示音（<1ms），返回耗时 ms。"""
        t0 = time.perf_counter()
        wav = synthesize_cue_beep(kind=kind, sample_rate=self.vad.sample_rate)
        self.player.enqueue(wav)
        return (time.perf_counter() - t0) * 1000.0

    def _set_state(self, state: str) -> None:
        if state == self._state:
            return
        self._state = state
        if self.on_state is not None:
            with contextlib.suppress(Exception):
                self.on_state(state)

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def active_cloud_client(self) -> Optional[Any]:
        if self._mode == "deepseek":
            return self.deepseek
        if self._mode == "cloud":
            return self.bridge
        return None

    @property
    def is_local_mode(self) -> bool:
        return self._mode == "local" or self.active_cloud_client is None

    def set_mode(self, mode: str) -> str:
        target = normalize_service_mode(mode)
        if target == "cloud" and self.bridge is None:
            log.warning("cannot switch to cloud mode in-place: cloud bridge is not configured; staying in local mode")
            target = "local"
        elif target == "deepseek" and self.deepseek is None:
            log.warning("cannot switch to deepseek mode in-place: deepseek client is not configured; staying in local mode")
            target = "local"
        changed = target != self._mode
        self._mode = target
        if changed:
            log.info("service mode changed -> %s", self._mode)
            if self.on_mode_change is not None:
                with contextlib.suppress(Exception):
                    self.on_mode_change(self._mode)
        return self._mode

    def _emit_bubble(self, text: str, *, kind: str = "chat", is_error: bool = False) -> None:
        if self.on_bubble is not None and text:
            with contextlib.suppress(Exception):
                self.on_bubble(text, kind, is_error)

    @property
    def mic_paused(self) -> bool:
        return self._mic_paused

    def set_mic_paused(self, paused: bool) -> bool:
        target = bool(paused)
        changed = target != self._mic_paused
        self._mic_paused = target
        evt = self._mic_active_evt
        if evt is not None:
            if target:
                evt.clear()
            else:
                evt.set()
        if target:
            self._abort_asr()
            self.vad.reset()
            if self._state == "listening" and not self.busy:
                self._set_state("idle")
            elif self._state == "listening" and self.player.is_playing:
                self._set_state("speaking")
            if changed:
                log.info("mic capture paused")
        else:
            if changed:
                self.vad.reset()
                log.info("mic capture resumed")
        if changed and self.on_mic_paused is not None:
            with contextlib.suppress(Exception):
                self.on_mic_paused(target)
        return self._mic_paused

    @property
    def busy(self) -> bool:
        return (self._task is not None and not self._task.done()) or self.player.is_playing

    async def feed_audio(self, pcm: bytes) -> None:
        if self._mic_paused:
            return
        playing = self.player.is_playing
        if playing and not self.barge_in_enabled:
            if self.vad.in_speech or self._asr_session is not None:
                self._abort_asr()
            self.vad.reset()
            return  # 半双工：她说话时不听
        self.vad.boost = self.barge_in_boost if playing else 1.0
        for ev in self.vad.process(pcm):
            await self.on_vad_event(ev)

    def _abort_asr(self) -> None:
        if self._asr_session is not None:
            self._asr_session.abort()
            self._asr_session = None

    async def on_vad_event(self, ev: VADEvent) -> None:
        if ev.kind == "start":
            self._utterance_during_playback = bool(self.player.is_playing or self.vad.in_echo_window)
            confirm_pending = self._is_confirm_pending()
            if confirm_pending:
                # 等待确认期间用户开口（如说“确认/取消”）：绝不取消正在等待确认的技能任务，仅停止播报提示音
                self.player.stop()
            else:
                if self.skill_dispatcher is not None:
                    snap = self.skill_dispatcher.capture_foreground_window()
                    if snap:
                        log.info(
                            "pre-ASR focus remembered: hwnd=%s exe=%s focus_hwnd=%s uia=%s/%s",
                            snap.get("hwnd"),
                            snap.get("exe_name"),
                            snap.get("focus_hwnd"),
                            snap.get("uia_control_type_name"),
                            snap.get("uia_automation_id") or snap.get("uia_name"),
                        )
                if self.busy and self.barge_in_enabled:
                    await self.barge_in()
            self._abort_asr()
            self._vad_start_ts = time.perf_counter()
            self._set_state("listening")
            try:
                if hasattr(self.asr, "prewarm"):
                    self.asr.prewarm()
                self._asr_session = self.asr.start_session()
                self._asr_session.feed(ev.data)
            except Exception:
                log.exception("asr session start failed")
                self._asr_session = None
                if not self.busy:
                    self._set_state("idle")
        elif ev.kind == "audio":
            if self._asr_session is not None:
                self._asr_session.feed(ev.data)
        elif ev.kind == "end":
            session, self._asr_session = self._asr_session, None
            from_playback = self._utterance_during_playback
            self._utterance_during_playback = False
            if session is None:
                if not self.busy:
                    self._set_state("idle")
                return
            if ev.duration_ms < self.min_utterance_ms:
                session.abort()
                self._set_state("speaking" if self.player.is_playing else "idle")
                return
            prof = TurnLatencyProfile(
                vad_start_ts=self._vad_start_ts,
                vad_end_ts=time.perf_counter(),
                vad_speech_ms=ev.duration_ms,
                vad_silence_tail_ms=ev.silence_tail_ms,
            )
            if self._is_confirm_pending():
                # 独立任务处理语音确认，不覆盖主 _task
                ct = asyncio.create_task(self._handle_confirm_utterance(session, prof))
                self._confirm_tasks.add(ct)
                ct.add_done_callback(self._confirm_tasks.discard)
                return
            self._set_state("thinking")
            self._task = asyncio.create_task(
                self._handle_utterance(session, self._gen, prof, from_playback_barge_in=from_playback)
            )

    async def stop_speech(self, *, source: str = "ui") -> dict[str, Any]:
        """
        随时打断说话（语音指令“闭嘴/停/别说了”或 UI 按钮/快捷键）：
        - 立即停止音频播放并清空播放/TTS 队列；
        - 取消进行中的回复/云端流式读取/提示音合成任务；
        - 确保麦克风恢复监听，状态回到 idle。
        """
        self.stop_speech_count += 1
        self._gen += 1
        self.player.stop()
        self.vad.clear_echo()
        self.vad.reset()
        self._replying = False
        for ct in list(self._cue_tasks):
            if not ct.done():
                ct.cancel()
        cur = asyncio.current_task()
        t, self._task = self._task, None
        if t is not None and t is not cur and not t.done():
            t.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        if self._mic_paused:
            self.set_mic_paused(False)
        self._set_state("idle")
        log.info("stop_speech: playback stopped & TTS queue cleared (source=%s)", source)
        return {
            "type": "done",
            "local_handled": True,
            "intent": "stop_speech",
            "ok": True,
            "status": "ok",
            "source": source,
            "emotion": "calm",
            "action": None,
        }

    async def barge_in(self) -> None:
        self.barge_in_count += 1
        self._gen += 1
        self.player.stop()
        self.vad.clear_echo()
        self._replying = False
        for ct in list(self._cue_tasks):
            if not ct.done():
                ct.cancel()
        cur = asyncio.current_task()
        t, self._task = self._task, None
        if t is not None and t is not cur and not t.done():
            t.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        log.info("barge-in: playback stopped")

    async def _handle_confirm_utterance(self, session: ASRSession, prof: TurnLatencyProfile) -> None:
        t_asr = time.perf_counter()
        try:
            text = (await session.finish() or "").strip()
        except asyncio.CancelledError:
            session.abort()
            raise
        except Exception:
            log.exception("asr failed during confirm")
            return
        prof.asr_ms = (time.perf_counter() - t_asr) * 1000.0
        if not text:
            return
        log.info("user (confirm): %s", text)
        if self.on_user_text:
            self.on_user_text(text)
        decision = match_confirm_decision(text)
        if decision is not None and self._resolve_pending_confirm is not None and self._is_confirm_pending():
            approved, remember = decision
            resolved = self._invoke_resolve_confirm(approved, remember)
            prof.path = "voice_confirm"
            prof.reaction_ms = (time.perf_counter() - prof.vad_end_ts) * 1000.0
            self._log_latency(prof)
            if resolved:
                log.info("voice confirm resolved: approved=%s remember=%s text=%r", approved, remember, text)
                return
        # 若确认窗口刚刚结束，兜底作为普通语句处理
        if not self._is_confirm_pending():
            await self.reply(text, self._gen, latency_profile=prof)

    def _read_config_sig(self) -> Optional[tuple[int, int]]:
        if not self.config_path:
            return None
        try:
            st = os.stat(self.config_path)
            return (int(st.st_mtime_ns), int(st.st_size))
        except OSError:
            return None

    def reload_whitelist_from_config(self, *, force: bool = False) -> bool:
        """
        检测配置文件变动并热重载应用白名单（无需重启语音服务）：
        同步更新 self.whitelist、local_router 别名索引与 skill_dispatcher.whitelist。
        """
        if not self.config_path:
            return False
        sig = self._read_config_sig()
        if sig is None:
            return False
        if not force and sig == self._config_sig:
            return False
        try:
            with open(self.config_path, "r", encoding="utf-8") as f:
                raw_cfg = json.load(f)
        except (OSError, ValueError) as exc:
            log.warning("whitelist hot-reload skipped (read error on %s): %s", self.config_path, exc)
            return False
        if not isinstance(raw_cfg, Mapping):
            self._config_sig = sig
            return False

        old_names = self.whitelist.names()
        new_wl = AppWhitelist.from_config(
            raw_cfg.get("whitelist"),
            popen=self.whitelist.popen,
            check_exists=self.whitelist.check_exists,
            clock=self.whitelist.clock,
            sleep=self.whitelist.sleep,
            process_controller=self.whitelist.process_controller,
        )
        self.whitelist = new_wl
        if self.local_router is not None:
            self.local_router.refresh_whitelist(new_wl)
        if self.skill_dispatcher is not None:
            self.skill_dispatcher.whitelist = new_wl
            skills_raw = raw_cfg.get("skills")
            if isinstance(skills_raw, Mapping):
                has_explicit_apps = (
                    "auto_approve_open_apps" in skills_raw
                    or "auto_approve_apps" in skills_raw
                )
                if has_explicit_apps:
                    open_apps: list[str] = []
                    for key in ("auto_approve_open_apps", "auto_approve_apps"):
                        val = skills_raw.get(key)
                        if isinstance(val, list):
                            open_apps.extend(str(x).strip() for x in val if isinstance(x, str) and x.strip())
                    self.skill_dispatcher.set_auto_approve_open_apps(open_apps)
                if "auto_approve_open_local" in skills_raw or "auto_approve_local_whitelist" in skills_raw:
                    self.skill_dispatcher.auto_approve_open_local = bool(
                        skills_raw.get("auto_approve_open_local", skills_raw.get("auto_approve_local_whitelist", False))
                    )
                    self.skill_dispatcher.auto_approve_local_whitelist = self.skill_dispatcher.auto_approve_open_local
                if "auto_approve_type_text" in skills_raw:
                    self.skill_dispatcher.set_auto_approve_type_text(bool(skills_raw.get("auto_approve_type_text")))
                if "type_text_voice_consent" in skills_raw:
                    self.skill_dispatcher.type_text_voice_consent = bool(skills_raw.get("type_text_voice_consent"))
        self._config_sig = sig
        new_names = new_wl.names()
        log.info(
            "whitelist hot-reloaded from %s: %s -> %s",
            self.config_path,
            old_names,
            new_names,
        )
        return True

    async def watch_config_loop(self, interval_sec: float = 1.0) -> None:
        """后台低开销轮询配置文件变动，自动热重载白名单。"""
        poll = max(0.2, float(interval_sec))
        while True:
            await asyncio.sleep(poll)
            with contextlib.suppress(Exception):
                self.reload_whitelist_from_config()

    def _effective_asr_timeout(self) -> Optional[float]:
        if self.asr_timeout_sec is not None and self.asr_timeout_sec > 0:
            return self.asr_timeout_sec
        asr_t = getattr(self.asr, "timeout", None)
        if isinstance(asr_t, (int, float)) and asr_t > 0:
            return float(asr_t) + 0.5
        return None

    async def _handle_utterance(
        self,
        session: ASRSession,
        gen: int,
        prof: Optional[TurnLatencyProfile] = None,
        *,
        from_playback_barge_in: bool = False,
    ) -> None:
        prof = prof or TurnLatencyProfile(vad_end_ts=time.perf_counter())
        t_asr = time.perf_counter()
        asr_timeout = self._effective_asr_timeout()
        try:
            coro = session.finish()
            raw_text = await (asyncio.wait_for(coro, timeout=asr_timeout) if asr_timeout else coro)
            text = (raw_text or "").strip()
        except asyncio.CancelledError:
            session.abort()
            raise
        except (TimeoutError, asyncio.TimeoutError):
            session.abort()
            prof.asr_ms = (time.perf_counter() - t_asr) * 1000.0
            prof.path = "asr_timeout"
            prof.cue_mode = "beep"
            prof.cue_cached = True
            log.warning("asr timeout after %.1fms (limit=%s)", prof.asr_ms, asr_timeout)
            if gen == self._gen:
                prof.cue_ms = self.play_cue_beep("error")
                self._emit_bubble("语音识别超时了，请再说一遍哦。", kind="error", is_error=True)
                prof.reaction_ms = (time.perf_counter() - prof.vad_end_ts) * 1000.0
                self._log_latency(prof)
                if not self.player.is_playing and not self.vad.in_speech:
                    self._set_state("idle")
            return
        except Exception as exc:
            session.abort()
            prof.asr_ms = (time.perf_counter() - t_asr) * 1000.0
            prof.path = "asr_error"
            prof.cue_mode = "beep"
            prof.cue_cached = True
            log.exception("asr failed: %s", exc)
            if gen == self._gen:
                prof.cue_ms = self.play_cue_beep("error")
                self._emit_bubble("语音识别失败了，请稍后再试哦。", kind="error", is_error=True)
                prof.reaction_ms = (time.perf_counter() - prof.vad_end_ts) * 1000.0
                self._log_latency(prof)
                if not self.player.is_playing and not self.vad.in_speech:
                    self._set_state("idle")
            return
        prof.asr_ms = (time.perf_counter() - t_asr) * 1000.0
        if not text or gen != self._gen:
            if gen == self._gen and not self.player.is_playing and not self.vad.in_speech:
                self._set_state("idle")
            return
        # 回声过滤：播放期间 barge-in 识别到刚播出的 TTS 句子片段时，丢弃不回复
        if from_playback_barge_in and self._is_playback_echo_text(text):
            log.info("echo_guard: ignored playback echo text=%r", text)
            if gen == self._gen and not self.player.is_playing and not self.vad.in_speech:
                self._set_state("idle")
            return
        log.info("user: %s", text)
        if self.on_user_text:
            self.on_user_text(text)
        # 兜底检查：若 ASR 完成时恰好有待确认弹窗，且文本是确认/拒绝短语，直接完成确认
        if self._is_confirm_pending() and self._resolve_pending_confirm is not None:
            decision = match_confirm_decision(text)
            if decision is not None:
                approved, remember = decision
                if self._invoke_resolve_confirm(approved, remember):
                    prof.path = "voice_confirm"
                    prof.reaction_ms = (time.perf_counter() - prof.vad_end_ts) * 1000.0
                    self._log_latency(prof)
                    return
        # 随时打断说话语音指令（闭嘴/停/别说了）：立即停止，不发云端、不再开口
        if is_stop_speech_utterance(text):
            await self.stop_speech(source="voice")
            return
        await self.reply(text, gen, latency_profile=prof)

    async def _deliver_local_cue(
        self,
        *,
        cue_text: str,
        ok: bool,
        skill_id: Optional[str],
        gen: int,
        prof: TurnLatencyProfile,
    ) -> None:
        """
        本地快路径反馈策略：
        - 纯本地模式 + beep（默认）：所有本地指令均使用 <1ms 本地提示音（ok/error）+ 桌面气泡，
          跳过 GPT-SoVITS 合成以保证极速响应；菲比 TTS 留给聊天回复。
        - 云端模式下：普通本地操作成功按 fast_path_cue_mode（默认 beep），
          失败或动态信息技能（tell_time / system_info）仍可语音播报真实结果。
        - none 模式：仅动作/情绪/气泡，不发声。
        """
        if gen != self._gen:
            return
        mode = self.fast_path_cue_mode

        if not self.speak_skill_result or mode == "none":
            prof.cue_mode = "none"
            return

        if mode == "beep" and self.is_local_mode:
            prof.cue_mode = "beep"
            prof.cue_ms = self.play_cue_beep("ok" if ok else "error")
            prof.cue_cached = True
            return

        must_speak = (not ok) or (skill_id in _SPEAK_REQUIRED_SKILLS)
        prof.cue_mode = "tts" if must_speak else mode

        if not must_speak:
            if mode == "beep":
                prof.cue_ms = self.play_cue_beep("ok")
                prof.cue_cached = True
                return
            if mode == "tts_parallel":
                if cue_text:
                    t_c = time.perf_counter()
                    cached_hit = await self.speak_brief(cue_text, parallel=True, gen=gen)
                    prof.cue_ms = (time.perf_counter() - t_c) * 1000.0
                    prof.cue_cached = cached_hit
                return
            if cue_text:
                t_c = time.perf_counter()
                cached_hit = await self.speak_brief(cue_text, parallel=False, gen=gen)
                prof.cue_ms = (time.perf_counter() - t_c) * 1000.0
                prof.cue_cached = cached_hit
            return

        if not ok and mode == "beep":
            self.play_cue_beep("error")
        if cue_text:
            t_c = time.perf_counter()
            use_parallel = self.parallel_cue and mode != "tts"
            cached_hit = await self.speak_brief(cue_text, parallel=use_parallel, gen=gen)
            prof.cue_ms = (time.perf_counter() - t_c) * 1000.0
            prof.cue_cached = cached_hit

    async def _execute_local_route(
        self,
        match: RouteMatch,
        *,
        gen: int,
        route_ms: float,
        prof: TurnLatencyProfile,
        deliver_cue: bool = True,
    ) -> Optional[dict[str, Any]]:
        """执行本地快路径命中指令，绝不伪造成功：仅在拿到真实执行结果后记录事件并（按需）简短播报。"""
        prof.path = "local_fastpath"
        prof.route_ms = route_ms

        if match.intent in ("pause_voice", "resume_voice"):
            t_sk = time.perf_counter()
            paused = bool(match.args.get("paused", match.intent == "pause_voice"))
            self.set_mic_paused(paused)
            prof.skill_ms = (time.perf_counter() - t_sk) * 1000.0
            prof.local_done_ms = (time.perf_counter() - prof.vad_end_ts) * 1000.0
            msg = "已暂停语音监听" if paused else "已恢复语音监听"
            cue = "好哒，先暂停语音监听啦。" if paused else "好哒，恢复语音监听啦。"
            self.event_feed.record(
                intent=match.intent,
                target="microphone",
                ok=True,
                status="ok",
                summary=msg,
            )
            log.info("fast_path %s -> ok (%.2fms)", match.intent, route_ms)
            self._emit_bubble(msg, kind="command", is_error=False)
            if deliver_cue:
                await self._deliver_local_cue(
                    cue_text=cue, ok=True, skill_id=None, gen=gen, prof=prof
                )
                prof.reaction_ms = (time.perf_counter() - prof.vad_end_ts) * 1000.0
                self._log_latency(prof)
            return {
                "type": "done",
                "local_handled": True,
                "intent": match.intent,
                "skill_id": None,
                "target": "microphone",
                "ok": True,
                "status": "ok",
                "message": msg,
                "speak": cue,
                "route_ms": round(route_ms, 3),
                "latency": prof.to_dict(),
                "emotion": "calm",
                "action": None,
            }

        if not match.skill_id or self.skill_dispatcher is None:
            log.warning(
                "local_router hit intent=%s skill=%r but skill_dispatcher is unavailable; falling through to cloud",
                match.intent,
                match.skill_id,
            )
            return None
        if self.skill_dispatcher.registry.get(match.skill_id) is None:
            log.warning(
                "local_router hit intent=%s skill=%r but skill is not registered (loaded=%s); falling through to cloud",
                match.intent,
                match.skill_id,
                sorted(m.id for m in self.skill_dispatcher.registry.list_manifests()),
            )
            return None

        t_sk = time.perf_counter()
        res = await self.run_skill(
            match.skill_id,
            match.args,
            source="local_fastpath",
            reason=match.reason,
            speak=False,
        )
        prof.skill_ms = (time.perf_counter() - t_sk) * 1000.0
        prof.local_done_ms = (time.perf_counter() - prof.vad_end_ts) * 1000.0
        if res is None:
            return None

        target_label = str(
            match.args.get("name")
            or match.args.get("app")
            or match.args.get("action")
            or match.args.get("clip_id")
            or (f"text:{str(match.args.get('text'))[:16]}" if match.args.get("text") else "")
            or ""
        )
        self.event_feed.record(
            intent=match.intent,
            target=target_label,
            ok=res.ok,
            status=res.status,
            summary=res.message or res.status,
        )
        log.info(
            "fast_path %s -> skill=%s ok=%s status=%s (route=%.2fms skill=%.1fms)",
            match.intent,
            match.skill_id,
            res.ok,
            res.status,
            route_ms,
            prof.skill_ms,
        )

        emo = "happy" if res.ok else "sad"
        if self.on_emotion is not None and gen == self._gen:
            with contextlib.suppress(Exception):
                self.on_emotion(emo)

        # 简短提示反馈：仅在拿到真实 SkillResult 后触发，绝不提前假装成功
        cue = res.speak or (res.message if not res.ok else "")
        if deliver_cue:
            await self._deliver_local_cue(
                cue_text=cue,
                ok=res.ok,
                skill_id=match.skill_id,
                gen=gen,
                prof=prof,
            )
            prof.reaction_ms = (time.perf_counter() - prof.vad_end_ts) * 1000.0
            self._log_latency(prof)

        return {
            "type": "done",
            "local_handled": True,
            "intent": match.intent,
            "skill_id": match.skill_id,
            "target": target_label,
            "ok": res.ok,
            "status": res.status,
            "message": res.message,
            "speak": cue,
            "data": res.data,
            "route_ms": round(route_ms, 3),
            "latency": prof.to_dict(),
            "emotion": emo,
            "action": None,
        }

    async def _reply_local_chat(
        self,
        text: str,
        *,
        gen: int,
        prof: TurnLatencyProfile,
    ) -> dict[str, Any]:
        """
        纯本地模式聊天兜底：
        - 绝不尝试连接云端 WS 或发送云端对话；
        - 命令错误（如未命中白名单）：立即 beep + 气泡，不等待 TTS；
        - 常见寒暄与自由聊天：人设化短句规则回复 + 菲比 TTS + 桌面气泡。
        """
        prof.path = "local_chat"
        t_rule = time.perf_counter()
        reply_text, emo, is_command_error = generate_local_chat_outcome(text)
        prof.route_ms += (time.perf_counter() - t_rule) * 1000.0

        if is_command_error:
            prof.cue_mode = "beep"
            prof.cue_cached = True
            if gen == self._gen:
                if self.on_emotion is not None:
                    with contextlib.suppress(Exception):
                        self.on_emotion(emo)
                prof.cue_ms = self.play_cue_beep("error")
                self._emit_bubble(reply_text, kind="command", is_error=True)
            log.info("pet (local_command_error, beep+bubble): %s", reply_text)
            prof.reaction_ms = (time.perf_counter() - prof.vad_end_ts) * 1000.0
            self._log_latency(prof)
            return {
                "type": "done",
                "local_handled": True,
                "local_chat": True,
                "is_error": True,
                "reply": reply_text,
                "emotion": emo,
                "action": None,
                "latency": prof.to_dict(),
            }

        prof.cue_mode = "tts"
        if gen == self._gen:
            if self.on_emotion is not None:
                with contextlib.suppress(Exception):
                    self.on_emotion(emo)
            self._emit_bubble(reply_text, kind="chat", is_error=False)

        clean = clean_for_tts(reply_text, self.strip_brackets)
        if clean and self.tts is not None and gen == self._gen:
            t_tts = time.perf_counter()
            wav: Optional[bytes] = None
            cached_hit = False
            if self.cue_cache is not None:
                wav = self.cue_cache.get(clean)
                if wav is not None:
                    cached_hit = True
            if wav is None:
                try:
                    wav = await self.tts.synthesize_async(clean)
                    if self.cue_cache is not None and wav:
                        self.cue_cache.put(clean, wav)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.warning("local_chat tts failed (bubble still shown): %s", exc)
                    wav = None
            prof.tts_first_ms = (time.perf_counter() - t_tts) * 1000.0
            prof.cue_cached = cached_hit
            if wav is not None and gen == self._gen:
                self.player.enqueue(wav)
                self._set_state("speaking")
                log.info("pet (local_chat): %s", clean)
                if self.on_reply_sentence:
                    with contextlib.suppress(Exception):
                        self.on_reply_sentence(clean)

        prof.reaction_ms = (time.perf_counter() - prof.vad_end_ts) * 1000.0
        self._log_latency(prof)
        return {
            "type": "done",
            "local_handled": True,
            "local_chat": True,
            "is_error": False,
            "reply": reply_text,
            "emotion": emo,
            "action": None,
            "latency": prof.to_dict(),
        }

    @staticmethod
    def _build_hybrid_cloud_prompt(
        *,
        user_text: str,
        local_done: Mapping[str, Any],
        prior_context: str = "",
    ) -> str:
        """构造云端混合路由消息：附带本轮本地已立即执行的事件与真实结果，并禁止云端重复执行。"""
        intent = str(local_done.get("intent") or local_done.get("skill_id") or "local_action")
        target = str(local_done.get("target") or "")
        ok = bool(local_done.get("ok", False))
        status = str(local_done.get("status") or ("ok" if ok else "failed"))
        msg = str(local_done.get("message") or "").strip()
        label = f"{intent}({target})" if target else intent
        if ok:
            directive = (
                f"[本地已立即执行完毕：{label}，结果=成功"
                + (f"，详情={msg}" if msg else "")
                + "。请勿再次下发任何 action 或 skill 指令，直接以小鱼儿的口吻自然简短地回应用户。]"
            )
        else:
            directive = (
                f"[本地已立即尝试执行：{label}，结果=未完成/失败(status={status}"
                + (f"，原因={msg}" if msg else "")
                + ")。请勿再次下发任何 action 或 skill 指令，请以小鱼儿的口吻如实告知用户未成功或已取消的情况，绝不能谎称成功。]"
            )
        parts: list[str] = []
        if prior_context:
            parts.append(prior_context)
        parts.append(directive)
        parts.append(user_text)
        return "\n".join(parts)

    async def _run_cloud_stream(
        self,
        outbound_text: str,
        *,
        gen: int,
        prof: TurnLatencyProfile,
        suppress_cloud_actions: bool = False,
    ) -> tuple[Optional[dict[str, Any]], str, bool]:
        """执行云端流式对话（AstrBot Bridge 或 DeepSeek 直连）、切句 TTS 与（非混合模式下的）技能触发。返回 (done_msg, full_reply, bridge_failed)。"""
        client = self.active_cloud_client
        assert client is not None
        splitter = SentenceSplitter(**self.splitter_cfg)
        sent_q: asyncio.Queue[Optional[str]] = asyncio.Queue()
        worker = asyncio.create_task(self._tts_worker(sent_q, gen, prof))
        done_msg: Optional[dict[str, Any]] = None
        reply_chunks: list[str] = []
        bridge_failed = False
        t_bridge = time.perf_counter()
        got_first_delta = False
        try:
            try:
                async with contextlib.aclosing(client.chat(outbound_text)) as stream:
                    async for ev in stream:
                        if ev["type"] == "delta":
                            if not got_first_delta:
                                got_first_delta = True
                                prof.bridge_first_delta_ms = (time.perf_counter() - t_bridge) * 1000.0
                            reply_chunks.append(ev["text"])
                            for s in splitter.feed(ev["text"]):
                                sent_q.put_nowait(s)
                        elif ev["type"] == "done":
                            prof.bridge_done_ms = (time.perf_counter() - t_bridge) * 1000.0
                            done_msg = ev
            except (BridgeError, OSError) as exc:
                bridge_failed = True
                log.error("cloud client error: %s", exc)
            for s in splitter.flush():
                sent_q.put_nowait(s)
            sent_q.put_nowait(None)
            full_reply = "".join(reply_chunks)
            skill_call_spec: Optional[tuple[str, dict[str, Any], str]] = None
            if done_msg is not None and gen == self._gen:
                resolved_emo = self._handle_done(
                    done_msg,
                    reply_text=full_reply,
                    execute_actions=not suppress_cloud_actions,
                )
                if resolved_emo is not None:
                    done_msg = {**done_msg, "emotion": resolved_emo}
                if suppress_cloud_actions:
                    if done_msg.get("action") or extract_skill_call_from_done(done_msg) is not None:
                        log.info(
                            "hybrid_cloud: suppressed duplicate cloud META action/skill (action=%r, skill=%r)",
                            done_msg.get("action"),
                            done_msg.get("skill"),
                        )
                    done_msg = {**done_msg, "action": None}
                    done_msg.pop("skill", None)
                else:
                    skill_call_spec = extract_skill_call_from_done(done_msg)
            elif full_reply and gen == self._gen:
                inferred = resolve_reply_emotion(None, full_reply)
                if self.on_emotion:
                    self.on_emotion(inferred)
            await worker
            if (
                not suppress_cloud_actions
                and skill_call_spec is not None
                and self.skill_dispatcher is not None
                and gen == self._gen
            ):
                sid, sargs, sreason = skill_call_spec
                t_sk = time.perf_counter()
                await self.run_skill(sid, sargs, source="cloud", reason=sreason, speak=True)
                prof.skill_ms = (time.perf_counter() - t_sk) * 1000.0
            return done_msg, full_reply, bridge_failed
        finally:
            if not worker.done():
                worker.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await worker

    async def reply(
        self,
        text: str,
        gen: Optional[int] = None,
        *,
        latency_profile: Optional[TurnLatencyProfile] = None,
    ) -> Optional[dict[str, Any]]:
        gen = self._gen if gen is None else gen
        prof = latency_profile or TurnLatencyProfile(vad_end_ts=time.perf_counter())
        prof.mode = self.mode
        self._replying = True

        # 0. 若配置文件有更新，路由前立即热重载白名单（仅一次 os.stat，<0.02ms）
        self.reload_whitelist_from_config()

        # 1. 本地快路径路由（纯规则 + 拼音/别名匹配，无 LLM，<5ms 目标）
        #    全模式（local / cloud / deepseek）均优先本地路由并立即执行，绝不等待 LLM 思考。
        if self.fast_path_enabled and self.local_router is not None:
            t_route = time.perf_counter()
            match = self.local_router.route(text)
            route_ms = (time.perf_counter() - t_route) * 1000.0
            prof.route_ms = route_ms
            if match is not None:
                log.info(
                    "local_router hit: mode=%s intent=%s skill=%s args=%s (%.2fms)",
                    self.mode,
                    match.intent,
                    match.skill_id,
                    match.args,
                    route_ms,
                )
                # 1A. 随时打断说话（闭嘴/停/别说了）：无论本地或云端模式都立即静默停止
                if match.intent == "stop_speech":
                    return await self.stop_speech(source="voice")

                # 1B. 纯本地模式：保持原有极速本地执行流程不变，不连云端
                if self.is_local_mode:
                    local_done: Optional[dict[str, Any]] = None
                    try:
                        local_done = await self._execute_local_route(
                            match, gen=gen, route_ms=route_ms, prof=prof, deliver_cue=True
                        )
                        if local_done is not None:
                            return local_done
                    finally:
                        if local_done is not None and gen == self._gen:
                            self._replying = False
                            if not self.player.is_playing and not self.vad.in_speech:
                                self._set_state("idle")
                else:
                    # 1C. 云端/DeepSeek 混合路由：
                    #     (1) 本地立即执行，绝不等待 LLM 思考；
                    #     (2) 记录本地完成计时后，再延迟调用云端/DeepSeek 以小鱼儿口吻回复；
                    #     (3) 禁止云端 META 重复执行；云端异常或空回复时本地诚实兜底。
                    prior_ctx = self.event_feed.consume_context_prefix() if self.event_feed is not None else ""
                    local_done = await self._execute_local_route(
                        match, gen=gen, route_ms=route_ms, prof=prof, deliver_cue=False
                    )
                    if local_done is not None:
                        if prof.local_done_ms <= 0.0:
                            prof.local_done_ms = (time.perf_counter() - prof.vad_end_ts) * 1000.0
                        log.info(
                            "local_immediate_exec mode=%s intent=%s skill=%s ok=%s status=%s "
                            "route_ms=%.2f skill_ms=%.1f local_done_ms=%.1f -> cloud_reply_after",
                            self.mode,
                            match.intent,
                            match.skill_id,
                            local_done.get("ok"),
                            local_done.get("status"),
                            route_ms,
                            prof.skill_ms,
                            prof.local_done_ms,
                        )
                        # 标记本轮事件已消费（避免下一轮重复附带）
                        if self.event_feed is not None:
                            self.event_feed.consume_context_prefix()
                        try:
                            prof.path = "cloud_hybrid"
                            if not self.player.is_playing and gen == self._gen:
                                self._set_state("thinking")
                            prof.cloud_start_ms = (time.perf_counter() - prof.vad_end_ts) * 1000.0
                            hybrid_text = self._build_hybrid_cloud_prompt(
                                user_text=text,
                                local_done=local_done,
                                prior_context=prior_ctx,
                            )
                            cloud_done, full_reply, bridge_failed = await self._run_cloud_stream(
                                hybrid_text,
                                gen=gen,
                                prof=prof,
                                suppress_cloud_actions=True,
                            )
                            clean_cloud_reply = clean_for_tts(full_reply, self.strip_brackets)
                            fallback_used = False
                            spoken_ok = False
                            if (bridge_failed or not clean_cloud_reply) and gen == self._gen:
                                # 云端混合模式硬性要求：云端失败或无可朗读回复时，强制说出一句本地提示句，
                                # 绝不降级成仅 beep 或静默，也不伪造成功。
                                fallback_used = True
                                ok_flag = bool(local_done.get("ok"))
                                fallback_cue = str(local_done.get("speak") or local_done.get("message") or "").strip()
                                if not fallback_cue:
                                    target_lbl = str(local_done.get("target") or "").strip()
                                    if ok_flag:
                                        fallback_cue = f"已经帮你处理好{target_lbl}啦。" if target_lbl else "已经帮你完成啦。"
                                    else:
                                        fallback_cue = f"没能完成{target_lbl}的操作哦。" if target_lbl else "刚才的操作没有完成哦。"
                                self._emit_bubble(
                                    fallback_cue,
                                    kind="command",
                                    is_error=not ok_flag,
                                )
                                prof.cue_mode = "tts_fallback"
                                t_c = time.perf_counter()
                                cached_hit = await self.speak_brief(fallback_cue, parallel=False, gen=gen)
                                prof.cue_ms = (time.perf_counter() - t_c) * 1000.0
                                prof.cue_cached = cached_hit
                                spoken_ok = bool(self.tts is not None)
                                if not spoken_ok:
                                    self.play_cue_beep("ok" if ok_flag else "error")
                            elif clean_cloud_reply and gen == self._gen:
                                spoken_ok = True
                                self._emit_bubble(
                                    full_reply.strip(),
                                    kind="chat",
                                    is_error=False,
                                )
                            if prof.reaction_ms <= 0.0:
                                prof.reaction_ms = (time.perf_counter() - prof.vad_end_ts) * 1000.0
                            self._log_latency(prof)
                            merged_emo = (
                                (cloud_done.get("emotion") if isinstance(cloud_done, Mapping) else None)
                                or local_done.get("emotion")
                                or "calm"
                            )
                            return {
                                **local_done,
                                "mode": self.mode,
                                "hybrid_cloud": True,
                                "local_executed_before_cloud": True,
                                "cloud_replied": bool(clean_cloud_reply) and not bridge_failed,
                                "spoken_confirmation": spoken_ok,
                                "fallback_local_cue": fallback_used,
                                "reply": full_reply,
                                "emotion": merged_emo,
                                "action": None,
                                "latency": prof.to_dict(),
                            }
                        finally:
                            if gen == self._gen:
                                self._replying = False
                                if not self.player.is_playing and not self.vad.in_speech:
                                    self._set_state("idle")

        # 1D. 纯本地模式：绝不尝试云端 WS 连接，走人设化短句兜底 + 菲比 TTS + 气泡
        if self.is_local_mode:
            try:
                return await self._reply_local_chat(text, gen=gen, prof=prof)
            finally:
                if gen == self._gen:
                    self._replying = False
                    if not self.player.is_playing and not self.vad.in_speech:
                        self._set_state("idle")

        # 2. 云端路径：附带近期未消费的本地操作记录，让小鱼儿知晓本地状态变化
        prof.path = "cloud"
        if not self.player.is_playing and gen == self._gen:
            self._set_state("thinking")
        prof.cloud_start_ms = (time.perf_counter() - prof.vad_end_ts) * 1000.0
        outbound_text = text
        if self.event_feed is not None:
            ctx_prefix = self.event_feed.consume_context_prefix()
            if ctx_prefix:
                outbound_text = f"{ctx_prefix}\n{text}"

        try:
            done_msg, _full_reply, _bridge_failed = await self._run_cloud_stream(
                outbound_text,
                gen=gen,
                prof=prof,
                suppress_cloud_actions=False,
            )
            if prof.reaction_ms <= 0.0:
                prof.reaction_ms = (time.perf_counter() - prof.vad_end_ts) * 1000.0
            self._log_latency(prof)
            return done_msg
        finally:
            if gen == self._gen:
                self._replying = False
                if not self.player.is_playing and not self.vad.in_speech:
                    self._set_state("idle")

    async def _tts_worker(
        self,
        q: asyncio.Queue[Optional[str]],
        gen: int,
        prof: Optional[TurnLatencyProfile] = None,
    ) -> None:
        first_done = False
        while True:
            s = await q.get()
            if s is None:
                return
            if gen != self._gen:
                return
            clean = clean_for_tts(s, self.strip_brackets)
            if not clean:
                continue
            t_tts = time.perf_counter()
            try:
                wav = await self.tts.synthesize_async(clean)
            except Exception as exc:
                log.error("tts failed for %r: %s", clean[:30], exc)
                continue
            if gen != self._gen:  # 与 enqueue 之间无 await，不会与 barge_in 竞态
                return
            if not first_done and prof is not None:
                first_done = True
                prof.tts_first_ms = (time.perf_counter() - t_tts) * 1000.0
                if prof.reaction_ms <= 0.0:
                    prof.reaction_ms = (time.perf_counter() - prof.vad_end_ts) * 1000.0
            self._record_spoken_text(clean)
            self.player.enqueue(wav)
            self._set_state("speaking")
            log.info("pet: %s", clean)
            if self.on_reply_sentence:
                self.on_reply_sentence(clean)

    def _handle_done(
        self,
        done: Mapping[str, Any],
        reply_text: str = "",
        *,
        execute_actions: bool = True,
    ) -> Optional[str]:
        raw_emotion = done.get("emotion")
        resolved = resolve_reply_emotion(raw_emotion, reply_text)
        if resolved != (raw_emotion.strip().lower() if isinstance(raw_emotion, str) else ""):
            log.info("emotion fallback inferred: %s (meta=%r)", resolved, raw_emotion)
        if self.on_emotion:
            self.on_emotion(resolved)
        action = done.get("action")
        if action and execute_actions:
            result = self.whitelist.execute_action(action)
            log.info("action %s -> %s", action, result)
            if self.on_action_result:
                self.on_action_result(result)
        return resolved

    async def speak_brief(
        self,
        text: str,
        *,
        parallel: bool = False,
        gen: Optional[int] = None,
    ) -> bool:
        """
        简短口头播报技能结果：
        - 优先查 CueAudioCache，命中 0ms 直接入队播放；
        - parallel=True 时未命中缓存将在后台异步任务中合成并播放，不阻塞主链路；
        - 返回是否命中缓存。
        """
        clean = clean_for_tts(text, self.strip_brackets)
        if not clean or self.tts is None:
            return False
        target_gen = self._gen if gen is None else gen

        if self.cue_cache is not None:
            cached_wav = self.cue_cache.get(clean)
            if cached_wav is not None:
                if target_gen == self._gen:
                    self._record_spoken_text(clean)
                    self.player.enqueue(cached_wav)
                    self._set_state("speaking")
                    if self.on_reply_sentence:
                        with contextlib.suppress(Exception):
                            self.on_reply_sentence(clean)
                return True

        async def _synth_and_play() -> None:
            try:
                wav = await self.tts.synthesize_async(clean)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("brief skill tts skipped: %s", exc)
                return
            if self.cue_cache is not None:
                self.cue_cache.put(clean, wav)
            if target_gen != self._gen:
                return
            self._record_spoken_text(clean)
            self.player.enqueue(wav)
            self._set_state("speaking")
            if self.on_reply_sentence:
                with contextlib.suppress(Exception):
                    self.on_reply_sentence(clean)

        if parallel:
            task = asyncio.create_task(_synth_and_play())
            self._cue_tasks.add(task)
            task.add_done_callback(self._cue_tasks.discard)
            return False

        await _synth_and_play()
        return False

    async def run_skill(
        self,
        skill_id: str,
        args: Any = None,
        *,
        source: str = "local",
        reason: str = "",
        speak: bool = True,
    ) -> Optional[SkillResult]:
        if self.skill_dispatcher is None:
            return None
        result = await self.skill_dispatcher.dispatch(
            skill_id,
            args,
            source=source,
            reason=reason,
        )
        log.info("skill %s (%s) -> ok=%s status=%s", skill_id, source, result.ok, result.status)
        if source == "menu" and self.event_feed is not None:
            target_label = str(args.get("name") or args.get("action") or args.get("clip_id") or "") if isinstance(args, Mapping) else ""
            self.event_feed.record(
                intent=skill_id,
                target=target_label,
                ok=result.ok,
                status=result.status,
                summary=result.message or result.status,
            )
        if self.on_skill_result is not None:
            with contextlib.suppress(Exception):
                self.on_skill_result(result)
        if speak and self.speak_skill_result and result.speak:
            await self.speak_brief(result.speak)
        return result

    async def run_microphone(self, mic: MicrophoneSource) -> None:
        self._mic_active_evt = asyncio.Event()
        if not self._mic_paused:
            self._mic_active_evt.set()
        while True:
            if self._mic_paused:
                await self._mic_active_evt.wait()
                continue
            async for frame in mic.frames(is_paused=lambda: self._mic_paused):
                await self.feed_audio(frame)

    async def wait_reply(self) -> None:
        t = self._task
        if t is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await t


# =====================================================================
# 组装 / 入口
# =====================================================================

def build_bridge(cfg: Mapping[str, Any]) -> BridgeClient:
    b = cfg["bridge"]
    token = resolve_secret(b, "token", "token_env", required=True, what="bridge token")
    url = str(b.get("url", ""))
    if not url.startswith(("ws://", "wss://")) or is_placeholder(url) or "<" in url:
        raise ConfigError("bridge.url must be ws://<host>:18765 or wss://...")
    if url.startswith("ws://") and not any(h in url for h in ("127.0.0.1", "localhost")):
        log.warning("bridge uses plaintext ws:// over network; prefer wss:// or a VPN (see DEPLOY.md)")
    session_id = str(b.get("session_id") or "default").strip() or "default"
    log.info("bridge session_id=%s", session_id)
    return BridgeClient(url, token, session_id=session_id,
                        connect_timeout=float(b.get("connect_timeout", 10)),
                        reply_timeout=float(b.get("reply_timeout", 90)))


def build_deepseek(cfg: Mapping[str, Any]) -> DeepSeekClient:
    ds = cfg.get("deepseek") if isinstance(cfg.get("deepseek"), Mapping) else {}
    api_key = resolve_secret(ds, "api_key", "api_key_env", required=True, what="deepseek api key")
    base_url = str(ds.get("base_url") or "https://api.deepseek.com/v1").strip().rstrip("/")
    if not base_url.startswith(("http://", "https://")) or is_placeholder(base_url):
        raise ConfigError("deepseek.base_url must be http:// or https://")
    model = str(ds.get("model") or "deepseek-chat").strip() or "deepseek-chat"
    persona_prompt = str(ds.get("persona_prompt") or "").strip()
    timeout = float(ds.get("timeout", 30.0) or 30.0)
    max_history = int(ds.get("max_history", 16) or 16)
    use_proxy = bool(ds.get("use_system_proxy", False))
    log.info("deepseek configured base_url=%s model=%s", base_url, model)
    return DeepSeekClient(
        base_url=base_url,
        api_key=api_key,
        model=model,
        persona_prompt=persona_prompt,
        timeout=timeout,
        max_history=max_history,
        use_proxy=use_proxy,
    )


def build_service(cfg: Mapping[str, Any], *, with_asr: bool = True,
                  backend: Optional[OutputBackend] = None,
                  config_path: Optional[str] = None) -> VoiceService:
    audio = cfg["audio"]
    sr = int(audio.get("sample_rate", 16000))
    vad = EnergyVAD(sample_rate=sr, frame_ms=int(audio.get("frame_ms", 30)), **cfg["vad"])
    asr = create_asr(cfg["asr"], sr) if with_asr else MockASR({}, sr)
    tts = GPTSoVITSClient(**cfg["tts"])
    player = AudioPlayer(backend or SoundDeviceBackend(device=audio.get("output_device"))).start()
    wl = AppWhitelist.from_config(cfg.get("whitelist"))
    skills_cfg = cfg.get("skills") or {}
    dispatcher: Optional[SkillDispatcher] = None
    if skills_cfg.get("enabled", True):
        registry, skills_dir = load_skills_with_fallback(
            str(skills_cfg.get("dir") or ""),
            config_path=config_path,
        )
        loaded_names = sorted(m.id for m in registry.list_manifests())
        log.info("skills active (%d) from %s: %s", registry.count, skills_dir, loaded_names)
        dispatcher = SkillDispatcher(
            registry,
            whitelist=wl,
            confirm_timeout_sec=float(skills_cfg.get("confirm_timeout_sec", 15.0)),
            auto_approve_open_local=bool(
                skills_cfg.get("auto_approve_open_local", skills_cfg.get("auto_approve_local_whitelist", False))
            ),
            auto_approve_open_apps=skills_cfg.get("auto_approve_open_apps") or [],
            auto_approve_close_local=bool(skills_cfg.get("auto_approve_close_local", False)),
            auto_approve_type_text=bool(skills_cfg.get("auto_approve_type_text", False)),
            type_text_voice_consent=bool(skills_cfg.get("type_text_voice_consent", True)),
            auto_approve_apps=skills_cfg.get("auto_approve_apps") or [],
        )
    bi = cfg.get("barge_in", {})
    fp_cfg = cfg.get("fast_path") or {}
    mode = resolve_service_mode(cfg)
    bridge_client: Optional[BridgeClient] = None
    deepseek_client: Optional[DeepSeekClient] = None
    if mode == "cloud":
        bridge_client = build_bridge(cfg)
    elif mode == "deepseek":
        deepseek_client = build_deepseek(cfg)
    else:
        log.info("service configured in local-only mode (bridge disabled; no cloud WS connection)")
    return VoiceService(
        asr=asr, bridge=bridge_client, deepseek=deepseek_client, tts=tts, player=player, whitelist=wl, vad=vad,
        mode=mode,
        splitter_cfg=cfg.get("splitter"), min_utterance_ms=float(cfg["vad"].get("min_utterance_ms", 300)),
        barge_in=bool(bi.get("enabled", True)),
        barge_in_boost=float(bi.get("threshold_boost", 2.0)),
        barge_in_echo_ratio=float(bi.get("echo_ratio", 1.6)),
        barge_in_echo_hold_ms=int(bi.get("echo_hold_ms", 210)),
        text_echo_guard=bool(bi.get("text_echo_guard", True)),
        on_emotion=lambda e: log.info("emotion: %s", e),
        skill_dispatcher=dispatcher,
        speak_skill_result=bool(skills_cfg.get("speak_result", True)),
        fast_path_enabled=bool(fp_cfg.get("enabled", True)),
        fast_path_cue_mode=str(fp_cfg.get("cue_mode", "beep")),
        parallel_cue=bool(fp_cfg.get("parallel_cue", True)),
        cache_cue_audio=bool(fp_cfg.get("cache_cue_audio", True)),
        cue_cache_max_entries=int(fp_cfg.get("cue_cache_max_entries", 64)),
        config_path=config_path,
    )


def attach_shell_ws(svc: VoiceService, ws_server: ShellWSServer) -> None:
    """将 VoiceService 的状态、情绪、麦克风开关、技能系统与播放器音量事件绑定到 ShellWSServer。"""
    prev_emotion = svc.on_emotion
    prev_state = svc.on_state
    prev_level = svc.player.on_level
    prev_mic_paused = svc.on_mic_paused
    prev_skill_result = svc.on_skill_result
    prev_mode_change = svc.on_mode_change
    prev_bubble = svc.on_bubble

    def _on_emotion(emo: str) -> None:
        if prev_emotion is not None:
            prev_emotion(emo)
        ws_server.publish_emotion(emo)

    def _on_state(st: str) -> None:
        if prev_state is not None:
            prev_state(st)
        ws_server.publish_state(st)

    def _on_level(lv: float) -> None:
        if prev_level is not None:
            prev_level(lv)
        ws_server.publish_level(lv)

    def _on_mic_paused(paused: bool) -> None:
        if prev_mic_paused is not None:
            prev_mic_paused(paused)
        ws_server.publish_mic_paused(paused)

    def _on_skill_result(res: SkillResult) -> None:
        if prev_skill_result is not None:
            prev_skill_result(res)
        ws_server.publish_skill_result(res.to_dict())

    def _on_mode_change(mode: str) -> None:
        if prev_mode_change is not None:
            prev_mode_change(mode)
        ws_server.publish_mode(mode)

    def _on_bubble(text: str, kind: str, is_error: bool) -> None:
        if prev_bubble is not None:
            prev_bubble(text, kind, is_error)
        ws_server.publish_bubble(text, kind=kind, is_error=is_error)

    svc.on_emotion = _on_emotion
    svc.on_state = _on_state
    svc.player.on_level = _on_level
    svc.on_mic_paused = _on_mic_paused
    svc.on_skill_result = _on_skill_result
    svc.on_mode_change = _on_mode_change
    svc.on_bubble = _on_bubble
    ws_server.set_mic_pause_handler(svc.set_mic_paused)
    ws_server.publish_mic_paused(svc.mic_paused)
    ws_server.set_mode_change_handler(svc.set_mode)
    ws_server.publish_mode(svc.mode)
    ws_server.set_stop_speech_handler(lambda src: svc.stop_speech(source=src))

    if svc.skill_dispatcher is not None:
        svc.skill_dispatcher.confirm_callback = ws_server.request_skill_confirm
        svc.skill_dispatcher.trigger_motion = ws_server.publish_motion
        svc.set_confirm_channel(
            has_pending=ws_server.has_pending_confirm,
            resolve_pending=lambda approved, remember=False: ws_server.resolve_pending_confirm(
                approved, source="voice", remember=remember
            ),
        )
        ws_server.set_confirm_requested_handler(lambda _req: svc.play_cue_beep("confirm"))
        ws_server.set_skills(svc.skill_dispatcher.registry.list_public())
        ws_server.set_skill_run_handler(
            lambda sid, sargs: svc.run_skill(sid, sargs, source="menu", speak=True)
        )


async def amain(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    logging.getLogger().setLevel(str(cfg.get("log_level", "INFO")).upper())
    svc = build_service(cfg, with_asr=not args.text, config_path=args.config)
    if cfg["tts"].get("load_weights_on_start"):
        await asyncio.to_thread(svc.tts.load_weights)
    log.info("whitelist apps: %s", svc.whitelist.names())

    shell_cfg = cfg.get("shell") or {}
    shell_ws: Optional[ShellWSServer] = None
    shell_web: Optional[ShellWebServer] = None
    if shell_cfg.get("enabled", True):
        sh_host = str(shell_cfg.get("host", "127.0.0.1"))
        sh_port = int(shell_cfg.get("port", 18766))
        shell_ws = ShellWSServer(host=sh_host, port=sh_port)
        attach_shell_ws(svc, shell_ws)
        await shell_ws.start()
        if shell_cfg.get("web_enabled", False):
            web_root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "shell", "web")
            if os.path.isdir(web_root):
                shell_web = ShellWebServer(
                    web_root=web_root,
                    host=sh_host,
                    port=int(shell_cfg.get("web_port", 18767)),
                ).start()
            else:
                log.warning("shell/web directory not found at %s; web server skipped", web_root)

    config_watch_task: Optional[asyncio.Task[Any]] = None
    try:
        if svc.config_path:
            config_watch_task = asyncio.create_task(svc.watch_config_loop(1.0))
        if not svc.is_local_mode and svc.bridge is not None:
            try:
                await svc.bridge.connect()
            except (BridgeError, OSError) as exc:
                # 云端桥暂时未连通时不阻塞本地壳服务与麦克风重连，首次对话时会自动重连
                log.warning("initial bridge connect failed (will retry on utterance): %s", exc)
        else:
            log.info("running in local-only mode: cloud bridge WS connection skipped")
        if args.text:
            await svc.reply(args.text)
            await asyncio.to_thread(svc.player.wait_idle, 120.0)
            return 0
        audio = cfg["audio"]
        mic = MicrophoneSource(sample_rate=svc.vad.sample_rate, frame_samples=svc.vad.frame_samples,
                               device=audio.get("input_device"))
        await svc.run_microphone(mic)
        return 0
    finally:
        if config_watch_task is not None:
            config_watch_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await config_watch_task
        if shell_web is not None:
            shell_web.stop()
        if shell_ws is not None:
            await shell_ws.stop()
        if svc.bridge is not None:
            await svc.bridge.close()
        svc.player.close()


def main(argv: Optional[list[str]] = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser(description="小鱼儿桌宠本地语音服务（包2）")
    p.add_argument("--config", default="config.json")
    p.add_argument("--text", help="跳过麦克风/ASR，直接发这句话给云端并播放回复")
    p.add_argument("--list-devices", action="store_true")
    args = p.parse_args(argv)
    if args.list_devices:
        import sounddevice as sd
        print(sd.query_devices())
        return 0
    try:
        return asyncio.run(amain(args))
    except ConfigError as exc:
        log.error("config error: %s", exc)
        return 2
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
