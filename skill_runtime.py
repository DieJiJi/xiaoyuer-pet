# skill_runtime.py
"""
小鱼儿桌宠 技能系统运行时（Phase 2）。

职责：
1. SkillLoader / SkillRegistry：扫描 skills/<skill_id>/，校验 skill.json 与 handler.py，
   安全加载并注册有效技能；损坏或不符合安全规范的技能跳过并记录日志。
2. SkillDispatcher：统一权限门控（expression / read_only / sensitive）、冷却、超时、
   敏感数据脱敏、字节上限裁剪与审计日志。

安全红线：
- 权限裁决完全由本地端强制执行，云端不可越权覆写。
- expression：自动执行。
- read_only：自动执行并记录审计日志。
- sensitive：必须经过桌面确认（批准/拒绝，超时默认拒绝）并记录审计日志。
- 严禁下载远程代码、严禁通过系统 Shell 执行任意命令、严禁暴露本地敏感配置或密钥。
"""
from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import importlib.util
import inspect
import json
import logging
import os
import re
import shutil
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Optional

log = logging.getLogger("skills")
audit_log = logging.getLogger("skills.audit")

SKILL_ID_RE = re.compile(r"^[a-z0-9_-]{1,48}$")
VALID_TIERS = frozenset({"expression", "read_only", "sensitive"})
VALID_ENTRY_TYPES = frozenset({"python", "builtin"})

DEFAULT_TIMEOUT_MS = 5000
MAX_TIMEOUT_MS = 30000
DEFAULT_MAX_OUTPUT_BYTES = 4096
DEFAULT_CONFIRM_TIMEOUT_SEC = 15.0

# 回传或展示前的敏感凭据脱敏模式
_REDACT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"), "Bearer [REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b"), "sk-[REDACTED]"),
    (re.compile(r"(?i)(api[_-]?key|secret|password|token)\s*[:=]\s*['\"]?[^\s'\",;}{]{6,}['\"]?"), r"\1=[REDACTED]"),
)


def redact_text(text: str) -> str:
    if not isinstance(text, str) or not text:
        return ""
    out = text
    for pat, repl in _REDACT_PATTERNS:
        out = pat.sub(repl, out)
    return out


def sanitize_value(value: Any, *, _depth: int = 0) -> Any:
    """递归脱敏输出数据，限制嵌套深度。"""
    if _depth > 6:
        return "[truncated]"
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k, v in value.items():
            ks = str(k)
            if any(s in ks.lower() for s in ("token", "secret", "password", "api_key", "apikey")):
                out[ks] = "[REDACTED]"
            else:
                out[ks] = sanitize_value(v, _depth=_depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [sanitize_value(item, _depth=_depth + 1) for item in value[:100]]
    return redact_text(str(value))


def truncate_bytes(text: str, max_bytes: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    cut = raw[: max(0, max_bytes - 3)]
    return cut.decode("utf-8", errors="ignore") + "..."


@dataclass(slots=True)
class SkillManifest:
    id: str
    name: str
    description: str
    trigger_phrases: tuple[str, ...]
    tier: str
    entry_type: str
    version: str = "1.0.0"
    enabled: bool = True
    timeout_ms: int = DEFAULT_TIMEOUT_MS
    cooldown_ms: int = 0
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES
    default_args: dict[str, Any] = field(default_factory=dict)
    input_schema: dict[str, Any] = field(default_factory=dict)
    folder: str = ""

    def to_public_dict(self) -> dict[str, Any]:
        """暴露给桌面壳或云端的公开摘要（绝不含本地路径或密钥）。"""
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "trigger_phrases": list(self.trigger_phrases),
            "tier": self.tier,
            "entry_type": self.entry_type,
            "version": self.version,
            "default_args": dict(self.default_args),
            "input_schema": dict(self.input_schema),
        }


@dataclass(slots=True)
class RegisteredSkill:
    manifest: SkillManifest
    handler: Callable[..., Any]
    accepts_context: bool = False


@dataclass(slots=True)
class SkillContext:
    """传递给技能 handler.py 的受控本地上下文（绝不含本地敏感配置或密钥）。"""

    skill_id: str
    whitelist: Any = None
    trigger_motion: Optional[Callable[..., Any]] = None
    key_sender: Optional[Callable[[int, int], bool]] = None
    source: str = "local"


@dataclass(slots=True)
class SkillResult:
    ok: bool
    status: str
    skill_id: str
    skill_name: str = ""
    tier: str = ""
    message: str = ""
    speak: str = ""
    data: Any = None
    duration_ms: int = 0
    call_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "call_id": self.call_id,
            "skill_id": self.skill_id,
            "skill_name": self.skill_name,
            "tier": self.tier,
            "ok": self.ok,
            "status": self.status,
            "message": self.message,
            "speak": self.speak,
            "data": self.data,
            "duration_ms": self.duration_ms,
        }


ConfirmCallback = Callable[[dict[str, Any]], Awaitable[tuple[bool, str] | tuple[bool, str, bool]]]


def validate_manifest(data: Any, *, folder: str = "") -> SkillManifest:
    """校验 skill.json 内容；非法时抛出 ValueError。"""
    if not isinstance(data, Mapping):
        raise ValueError("skill.json root must be a JSON object")

    skill_id = data.get("id")
    if not isinstance(skill_id, str) or not SKILL_ID_RE.match(skill_id):
        raise ValueError(f"invalid skill id: {skill_id!r}")

    name = data.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("skill name must be a non-empty string")

    description = data.get("description")
    if not isinstance(description, str) or not description.strip():
        raise ValueError("skill description must be a non-empty string")

    tier = data.get("tier")
    if not isinstance(tier, str) or tier not in VALID_TIERS:
        raise ValueError(f"invalid skill tier: {tier!r} (must be one of {sorted(VALID_TIERS)})")

    entry_type = data.get("entry_type")
    if entry_type is None and isinstance(data.get("runtime"), Mapping):
        entry_type = data["runtime"].get("kind")
    if not isinstance(entry_type, str) or entry_type not in VALID_ENTRY_TYPES:
        raise ValueError(f"invalid entry_type: {entry_type!r}")

    raw_phrases = data.get("trigger_phrases", [])
    if not isinstance(raw_phrases, list) or not all(isinstance(p, str) and p.strip() for p in raw_phrases):
        raise ValueError("trigger_phrases must be a list of non-empty strings")
    phrases = tuple(p.strip() for p in raw_phrases)

    enabled = data.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError("enabled must be a boolean")

    version = str(data.get("version", "1.0.0")).strip() or "1.0.0"

    raw_timeout = data.get("timeout_ms", DEFAULT_TIMEOUT_MS)
    if not isinstance(raw_timeout, (int, float)) or isinstance(raw_timeout, bool) or raw_timeout <= 0:
        raise ValueError("timeout_ms must be a positive number")
    timeout_ms = min(MAX_TIMEOUT_MS, max(100, int(raw_timeout)))

    raw_cooldown = data.get("cooldown_ms", 0)
    if not isinstance(raw_cooldown, (int, float)) or isinstance(raw_cooldown, bool) or raw_cooldown < 0:
        raise ValueError("cooldown_ms must be a non-negative number")
    cooldown_ms = int(raw_cooldown)

    max_output_bytes = DEFAULT_MAX_OUTPUT_BYTES
    output_limits = data.get("output_limits")
    if isinstance(output_limits, Mapping) and "max_bytes" in output_limits:
        raw_max = output_limits["max_bytes"]
        if isinstance(raw_max, int) and not isinstance(raw_max, bool) and raw_max >= 128:
            max_output_bytes = min(65536, raw_max)

    default_args = data.get("default_args") or {}
    if not isinstance(default_args, Mapping):
        raise ValueError("default_args must be an object")

    input_schema = data.get("input_schema") or {}
    if not isinstance(input_schema, Mapping):
        raise ValueError("input_schema must be an object")

    return SkillManifest(
        id=skill_id,
        name=name.strip(),
        description=description.strip(),
        trigger_phrases=phrases,
        tier=tier,
        entry_type=entry_type,
        version=version,
        enabled=enabled,
        timeout_ms=timeout_ms,
        cooldown_ms=cooldown_ms,
        max_output_bytes=max_output_bytes,
        default_args=dict(default_args),
        input_schema=dict(input_schema),
        folder=folder,
    )


def _handler_accepts_context(fn: Callable[..., Any]) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    params = list(sig.parameters.values())
    if any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params):
        return True
    positional = [
        p for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    return len(positional) >= 2


def load_python_handler(handler_path: str, skill_id: str) -> tuple[Callable[..., Any], bool]:
    if not os.path.isfile(handler_path):
        raise FileNotFoundError(f"handler.py not found: {handler_path}")
    # 使用唯一模块名防止不同目录或重载时模块缓存冲突
    digest = hashlib.sha256(os.path.realpath(handler_path).encode("utf-8")).hexdigest()[:12]
    mod_name = f"_pet_skill_{skill_id}_{digest}"
    spec = importlib.util.spec_from_file_location(mod_name, handler_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot create module spec for {handler_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    run_fn = getattr(module, "run", None)
    if not callable(run_fn):
        raise AttributeError("handler.py must define a callable run(args) function")
    return run_fn, _handler_accepts_context(run_fn)


class SkillRegistry:
    """技能注册表：扫描、校验、加载并查询已注册技能。"""

    def __init__(self) -> None:
        self._skills: dict[str, RegisteredSkill] = {}
        self.skipped: dict[str, str] = {}

    def register(self, skill: RegisteredSkill) -> None:
        self._skills[skill.manifest.id] = skill

    def get(self, skill_id: str) -> Optional[RegisteredSkill]:
        if not isinstance(skill_id, str):
            return None
        return self._skills.get(skill_id.strip())

    def list_manifests(self) -> list[SkillManifest]:
        return [s.manifest for s in self._skills.values()]

    def list_public(self) -> list[dict[str, Any]]:
        return [s.manifest.to_public_dict() for s in self._skills.values()]

    @property
    def count(self) -> int:
        return len(self._skills)

    def load_directory(self, skills_dir: str) -> int:
        """扫描指定目录下所有技能子目录，返回本次成功注册的数量。"""
        loaded = 0
        if not skills_dir or not os.path.isdir(skills_dir):
            log.info("skills directory not found, skipping: %s", skills_dir)
            return 0

        root_real = os.path.realpath(skills_dir)
        for entry_name in sorted(os.listdir(root_real)):
            if entry_name.startswith((".", "_")):
                continue
            folder = os.path.realpath(os.path.join(root_real, entry_name))
            try:
                if os.path.commonpath([root_real, folder]) != root_real:
                    self.skipped[entry_name] = "path_traversal"
                    log.warning("skipping skill %r: path escapes skills root", entry_name)
                    continue
            except ValueError:
                self.skipped[entry_name] = "path_traversal"
                continue
            if not os.path.isdir(folder):
                continue

            manifest_path = os.path.join(folder, "skill.json")
            if not os.path.isfile(manifest_path):
                self.skipped[entry_name] = "missing skill.json"
                log.warning("skipping skill folder %r: missing skill.json", entry_name)
                continue

            try:
                with open(manifest_path, "r", encoding="utf-8") as f:
                    raw_manifest = json.load(f)
                manifest = validate_manifest(raw_manifest, folder=folder)
            except Exception as exc:
                self.skipped[entry_name] = f"invalid skill.json: {exc}"
                log.warning("skipping broken skill %r: invalid skill.json (%s)", entry_name, exc)
                continue

            if not manifest.enabled:
                self.skipped[manifest.id] = "disabled"
                log.info("skill %r is disabled, skipped", manifest.id)
                continue

            if manifest.id in self._skills:
                self.skipped[entry_name] = f"duplicate id {manifest.id}"
                log.warning("skipping duplicate skill id %r in folder %r", manifest.id, entry_name)
                continue

            handler_path = os.path.join(folder, "handler.py")
            try:
                run_fn, accepts_ctx = load_python_handler(handler_path, manifest.id)
            except Exception as exc:
                self.skipped[manifest.id] = f"handler load error: {exc}"
                log.warning("skipping broken skill %r: failed to load handler.py (%s)", manifest.id, exc)
                continue

            self.register(RegisteredSkill(manifest=manifest, handler=run_fn, accepts_context=accepts_ctx))
            loaded += 1
            log.info("skill registered: id=%s name=%s tier=%s", manifest.id, manifest.name, manifest.tier)
        return loaded

    @classmethod
    def from_directory(cls, skills_dir: str) -> "SkillRegistry":
        reg = cls()
        reg.load_directory(skills_dir)
        return reg


def _build_confirm_summary(manifest: SkillManifest, args: Mapping[str, Any]) -> str:
    if manifest.id == "open_app" and isinstance(args.get("name"), str) and args["name"].strip():
        return f"打开白名单应用：{args['name'].strip()}"
    if manifest.id == "close_app" and isinstance(args.get("name"), str) and args["name"].strip():
        return f"关闭白名单应用：{args['name'].strip()}"
    if args:
        compact = ", ".join(f"{k}={v}" for k, v in list(args.items())[:4])
        return f"{manifest.name}（{truncate_bytes(redact_text(compact), 120)}）"
    return f"执行敏感技能：{manifest.name}"


def _normalize_handler_output(
    raw: Any,
    *,
    manifest: SkillManifest,
    call_id: str,
    duration_ms: int,
) -> SkillResult:
    ok = True
    status = "ok"
    message = ""
    speak = ""
    data: Any = None

    if isinstance(raw, SkillResult):
        ok = raw.ok
        status = raw.status
        message = raw.message
        speak = raw.speak
        data = raw.data
    elif isinstance(raw, Mapping):
        ok = bool(raw.get("ok", True))
        status = str(raw.get("status") or ("ok" if ok else "execution_error"))
        message = str(raw.get("message") or raw.get("text") or "")
        speak = str(raw.get("speak") or "")
        data = raw.get("data")
        if not message and speak:
            message = speak
    elif isinstance(raw, str):
        message = raw
        speak = raw
    elif raw is None:
        ok = False
        status = "empty_result"
        message = f"{manifest.name}未返回执行结果"
    else:
        message = str(raw)

    safe_message = truncate_bytes(redact_text(message), manifest.max_output_bytes)
    safe_speak = truncate_bytes(redact_text(speak), min(manifest.max_output_bytes, 512)) if speak else ""
    safe_data = sanitize_value(data)
    try:
        serialized = json.dumps(safe_data, ensure_ascii=False)
        if len(serialized.encode("utf-8")) > manifest.max_output_bytes:
            safe_data = {"truncated": True, "preview": truncate_bytes(serialized, manifest.max_output_bytes)}
    except (TypeError, ValueError):
        safe_data = truncate_bytes(redact_text(str(safe_data)), manifest.max_output_bytes)

    return SkillResult(
        ok=ok,
        status=status,
        skill_id=manifest.id,
        skill_name=manifest.name,
        tier=manifest.tier,
        message=safe_message,
        speak=safe_speak,
        data=safe_data,
        duration_ms=duration_ms,
        call_id=call_id,
    )


class SkillDispatcher:
    """技能调度与权限门控执行器。"""

    def __init__(
        self,
        registry: SkillRegistry,
        *,
        whitelist: Any = None,
        trigger_motion: Optional[Callable[..., Any]] = None,
        key_sender: Optional[Callable[[int, int], bool]] = None,
        confirm_callback: Optional[ConfirmCallback] = None,
        confirm_timeout_sec: float = DEFAULT_CONFIRM_TIMEOUT_SEC,
        auto_approve_open_local: bool = False,
        auto_approve_open_apps: Optional[list[str] | tuple[str, ...] | set[str]] = None,
        auto_approve_close_local: bool = False,
        auto_approve_local_whitelist: bool = False,
        auto_approve_apps: Optional[list[str] | tuple[str, ...] | set[str]] = None,
        on_remember_open_app: Optional[Callable[[str], Any]] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.registry = registry
        self.whitelist = whitelist
        self.trigger_motion = trigger_motion
        self.key_sender = key_sender
        self.confirm_callback = confirm_callback
        self.confirm_timeout_sec = max(1.0, float(confirm_timeout_sec))
        # 拆分 open vs close 自动审批策略：
        # - open_app：支持按应用记住允许（auto_approve_open_apps）及本地全局开关（auto_approve_open_local），
        #   兼容旧配置 auto_approve_local_whitelist / auto_approve_apps（仅作用于 open_app）。
        # - close_app：安全红线要求始终确认（auto_approve_close_local 强制为 False）。
        self.auto_approve_open_local = bool(auto_approve_open_local or auto_approve_local_whitelist)
        self.auto_approve_local_whitelist = self.auto_approve_open_local
        self.auto_approve_close_local = False
        if auto_approve_close_local:
            log.warning("auto_approve_close_local is forced to False: close_app always requires confirmation")
        merged_open_apps: list[str] = []
        seen_cf: set[str] = set()
        for src_list in (auto_approve_open_apps or (), auto_approve_apps or ()):
            items = (src_list,) if isinstance(src_list, str) else src_list
            for item in items:
                if not isinstance(item, str):
                    continue
                name = item.strip()
                if name and name.casefold() not in seen_cf:
                    seen_cf.add(name.casefold())
                    merged_open_apps.append(name)
        self.auto_approve_open_app_names: list[str] = merged_open_apps
        self.auto_approve_open_apps: set[str] = set(seen_cf)
        self.auto_approve_apps: set[str] = self.auto_approve_open_apps
        self.on_remember_open_app = on_remember_open_app
        self.clock = clock
        self._last_run: dict[str, float] = {}
        self.audit_entries: list[dict[str, Any]] = []

    def remember_open_app(self, app_name: str) -> bool:
        """记住允许以后直接打开指定白名单应用（仅用于用户本地/菜单发起的 open_app）。"""
        if not isinstance(app_name, str) or not app_name.strip():
            return False
        canonical = app_name.strip()
        if self.whitelist is not None and hasattr(self.whitelist, "resolve"):
            entry = self.whitelist.resolve(canonical)
            if entry is not None:
                canonical = entry.name
        key = canonical.casefold()
        added = key not in self.auto_approve_open_apps
        if added:
            self.auto_approve_open_apps.add(key)
            self.auto_approve_open_app_names.append(canonical)
        if self.on_remember_open_app is not None:
            try:
                self.on_remember_open_app(canonical)
            except Exception as exc:
                log.warning("on_remember_open_app callback failed for %r: %s", canonical, exc)
        return added

    def set_auto_approve_open_apps(self, apps: Optional[list[str] | tuple[str, ...] | set[str]]) -> None:
        """热重载或同步允许直接打开的白名单应用集合。"""
        names: list[str] = []
        seen: set[str] = set()
        for item in apps or ():
            if isinstance(item, str) and item.strip():
                nm = item.strip()
                cf = nm.casefold()
                if cf not in seen:
                    seen.add(cf)
                    names.append(nm)
        self.auto_approve_open_app_names = names
        self.auto_approve_open_apps = seen
        self.auto_approve_apps = self.auto_approve_open_apps

    def _resolve_whitelist_entry(self, args: Mapping[str, Any]) -> Any:
        if self.whitelist is None or not hasattr(self.whitelist, "resolve"):
            return None
        raw_name = args.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            return None
        return self.whitelist.resolve(raw_name)

    def _can_auto_approve_local_whitelist(self, skill_id: str, args: Mapping[str, Any], source: str) -> bool:
        """
        仅允许用户本人通过本地快路径或桌面菜单（source in {'local_fastpath', 'menu'}）发起的白名单
        open_app 指令按配置或“以后直接打开”记住列表免去二次弹窗确认：
        - cloud 来源永远必须确认（即使应用已记住）；
        - close_app 永远必须确认（无论任何来源或配置）。
        """
        if source not in ("local_fastpath", "menu"):
            return False
        if skill_id != "open_app":
            return False
        entry = self._resolve_whitelist_entry(args)
        if entry is None:
            return False
        raw_name = str(args.get("name") or "")
        if self.auto_approve_open_local:
            return True
        if self.auto_approve_open_apps:
            candidates = {
                entry.name.strip().casefold(),
                raw_name.strip().casefold(),
            }
            if candidates & self.auto_approve_open_apps:
                return True
        return False

    def _record_audit(
        self,
        *,
        call_id: str,
        skill_id: str,
        tier: str,
        source: str,
        status: str,
        ok: bool,
        duration_ms: int,
    ) -> None:
        entry = {
            "ts": int(time.time() * 1000),
            "call_id": call_id,
            "skill_id": skill_id,
            "tier": tier,
            "source": source,
            "status": status,
            "ok": ok,
            "duration_ms": duration_ms,
        }
        self.audit_entries.append(entry)
        if len(self.audit_entries) > 500:
            del self.audit_entries[: len(self.audit_entries) - 500]
        audit_log.info(
            "skill_audit call_id=%s skill=%s tier=%s source=%s status=%s ok=%s duration_ms=%d",
            call_id,
            skill_id,
            tier,
            source,
            status,
            ok,
            duration_ms,
        )

    async def dispatch(
        self,
        skill_id: Any,
        args: Any = None,
        *,
        call_id: Optional[str] = None,
        source: str = "cloud",
        reason: str = "",
    ) -> SkillResult:
        cid = call_id or f"sc_{uuid.uuid4().hex[:10]}"
        t0 = self.clock()

        if not isinstance(skill_id, str) or not SKILL_ID_RE.match(skill_id.strip()):
            return SkillResult(
                ok=False,
                status="not_found",
                skill_id=str(skill_id or ""),
                message="技能名称无效",
                call_id=cid,
            )
        sid = skill_id.strip()
        reg = self.registry.get(sid)
        if reg is None:
            return SkillResult(
                ok=False,
                status="not_found",
                skill_id=sid,
                message=f"未找到技能：{sid}",
                call_id=cid,
            )

        manifest = reg.manifest
        if args is None:
            norm_args: dict[str, Any] = dict(manifest.default_args)
        elif isinstance(args, Mapping):
            norm_args = dict(args)
        else:
            res = SkillResult(
                ok=False,
                status="invalid_args",
                skill_id=sid,
                skill_name=manifest.name,
                tier=manifest.tier,
                message="技能参数必须是 JSON 对象",
                call_id=cid,
            )
            if manifest.tier in ("read_only", "sensitive"):
                self._record_audit(
                    call_id=cid, skill_id=sid, tier=manifest.tier, source=source,
                    status=res.status, ok=False, duration_ms=0,
                )
            return res

        # 冷却检查
        now = self.clock()
        if manifest.cooldown_ms > 0:
            last = self._last_run.get(sid)
            if last is not None and (now - last) * 1000.0 < manifest.cooldown_ms:
                res = SkillResult(
                    ok=False,
                    status="cooldown",
                    skill_id=sid,
                    skill_name=manifest.name,
                    tier=manifest.tier,
                    message=f"{manifest.name}冷却中，请稍后再试",
                    call_id=cid,
                )
                if manifest.tier in ("read_only", "sensitive"):
                    self._record_audit(
                        call_id=cid, skill_id=sid, tier=manifest.tier, source=source,
                        status=res.status, ok=False, duration_ms=0,
                    )
                return res

        # 权限门控：仅 sensitive 需要桌面/语音确认；expression 与 read_only 自动放行
        # 例外：用户通过本地语音或菜单发起的 open_app 若命中“以后直接打开”记住列表或显式开关则直接放行并记审计日志
        if manifest.tier == "sensitive" and self._can_auto_approve_local_whitelist(sid, norm_args, source):
            audit_log.info(
                "skill_confirm_bypassed call_id=%s skill=%s source=%s target=%r policy=auto_approve_open_local",
                cid,
                sid,
                source,
                norm_args.get("name"),
            )
        elif manifest.tier == "sensitive":
            if self.confirm_callback is None:
                res = SkillResult(
                    ok=False,
                    status="denied_no_shell",
                    skill_id=sid,
                    skill_name=manifest.name,
                    tier=manifest.tier,
                    message=f"已拒绝执行 {manifest.name}：桌面确认通道未就绪",
                    call_id=cid,
                )
                self._record_audit(
                    call_id=cid, skill_id=sid, tier=manifest.tier, source=source,
                    status=res.status, ok=False, duration_ms=int((self.clock() - t0) * 1000),
                )
                return res

            resolved_entry = self._resolve_whitelist_entry(norm_args) if sid == "open_app" else None
            can_remember_open = (
                sid == "open_app"
                and source in ("local_fastpath", "menu")
                and resolved_entry is not None
            )
            req_info = {
                "call_id": cid,
                "skill_id": sid,
                "skill_name": manifest.name,
                "tier": manifest.tier,
                "source": source,
                "can_remember": can_remember_open,
                "target_app": resolved_entry.name if resolved_entry is not None else "",
                "summary": _build_confirm_summary(manifest, norm_args),
                "reason": redact_text(str(reason or "")),
                "expires_in_ms": int(self.confirm_timeout_sec * 1000),
            }
            remember_requested = False
            try:
                raw_confirm = await asyncio.wait_for(
                    self.confirm_callback(req_info),
                    timeout=self.confirm_timeout_sec + 1.0,
                )
                if isinstance(raw_confirm, tuple) and len(raw_confirm) >= 3:
                    approved = bool(raw_confirm[0])
                    confirm_status = str(raw_confirm[1] or "")
                    remember_requested = bool(raw_confirm[2])
                elif isinstance(raw_confirm, tuple) and len(raw_confirm) == 2:
                    approved = bool(raw_confirm[0])
                    confirm_status = str(raw_confirm[1] or "")
                elif isinstance(raw_confirm, Mapping):
                    approved = bool(raw_confirm.get("approved", False))
                    confirm_status = str(raw_confirm.get("status") or "")
                    remember_requested = bool(raw_confirm.get("remember", False))
                else:
                    approved, confirm_status = False, "denied_by_policy"
            except asyncio.TimeoutError:
                approved, confirm_status = False, "denied_timeout"
            except Exception as exc:
                log.warning("skill confirm callback error for %s: %s", sid, exc)
                approved, confirm_status = False, "denied_by_policy"

            if not approved:
                deny_status = confirm_status or "denied_by_user"
                deny_msg = (
                    f"{manifest.name}确认超时，已自动拒绝"
                    if deny_status == "denied_timeout"
                    else f"已取消执行 {manifest.name}"
                )
                res = SkillResult(
                    ok=False,
                    status=deny_status,
                    skill_id=sid,
                    skill_name=manifest.name,
                    tier=manifest.tier,
                    message=deny_msg,
                    call_id=cid,
                )
                self._record_audit(
                    call_id=cid, skill_id=sid, tier=manifest.tier, source=source,
                    status=res.status, ok=False, duration_ms=int((self.clock() - t0) * 1000),
                )
                return res

            if remember_requested and can_remember_open and resolved_entry is not None:
                self.remember_open_app(resolved_entry.name)
                audit_log.info(
                    "skill_open_app_remembered call_id=%s skill=%s source=%s target=%r",
                    cid,
                    sid,
                    source,
                    resolved_entry.name,
                )

        # 执行技能处理器（带超时与异常兜底）
        ctx = SkillContext(
            skill_id=sid,
            whitelist=self.whitelist,
            trigger_motion=self.trigger_motion,
            key_sender=self.key_sender,
            source=source,
        )
        timeout_sec = manifest.timeout_ms / 1000.0
        try:
            if inspect.iscoroutinefunction(reg.handler):
                coro = reg.handler(norm_args, ctx) if reg.accepts_context else reg.handler(norm_args)
                raw_out = await asyncio.wait_for(coro, timeout=timeout_sec)
            else:
                if reg.accepts_context:
                    raw_out = await asyncio.wait_for(
                        asyncio.to_thread(reg.handler, norm_args, ctx),
                        timeout=timeout_sec,
                    )
                else:
                    raw_out = await asyncio.wait_for(
                        asyncio.to_thread(reg.handler, norm_args),
                        timeout=timeout_sec,
                    )
        except asyncio.TimeoutError:
            dur = int((self.clock() - t0) * 1000)
            res = SkillResult(
                ok=False,
                status="timeout",
                skill_id=sid,
                skill_name=manifest.name,
                tier=manifest.tier,
                message=f"{manifest.name}执行超时",
                duration_ms=dur,
                call_id=cid,
            )
            if manifest.tier in ("read_only", "sensitive"):
                self._record_audit(
                    call_id=cid, skill_id=sid, tier=manifest.tier, source=source,
                    status="timeout", ok=False, duration_ms=dur,
                )
            return res
        except Exception as exc:
            dur = int((self.clock() - t0) * 1000)
            log.exception("skill %s execution failed", sid)
            res = SkillResult(
                ok=False,
                status="execution_error",
                skill_id=sid,
                skill_name=manifest.name,
                tier=manifest.tier,
                message=f"{manifest.name}执行失败：{type(exc).__name__}",
                duration_ms=dur,
                call_id=cid,
            )
            if manifest.tier in ("read_only", "sensitive"):
                self._record_audit(
                    call_id=cid, skill_id=sid, tier=manifest.tier, source=source,
                    status="execution_error", ok=False, duration_ms=dur,
                )
            return res

        dur = int((self.clock() - t0) * 1000)
        self._last_run[sid] = self.clock()
        result = _normalize_handler_output(raw_out, manifest=manifest, call_id=cid, duration_ms=dur)
        if manifest.tier in ("read_only", "sensitive"):
            self._record_audit(
                call_id=cid,
                skill_id=sid,
                tier=manifest.tier,
                source=source,
                status=result.status,
                ok=result.ok,
                duration_ms=dur,
            )
        return result


def default_skills_dir() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "skills")


def packaged_defaults_skills_dir() -> str:
    return os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "defaults",
        "skills",
    )


def _dir_has_skills(path: str) -> bool:
    if not path or not os.path.isdir(path):
        return False
    try:
        for entry in os.listdir(path):
            if entry.startswith((".", "_")):
                continue
            if os.path.isfile(os.path.join(path, entry, "skill.json")):
                return True
    except OSError:
        return False
    return False


def resolve_skills_dir_candidates(
    configured_dir: str = "",
    *,
    config_path: Optional[str] = None,
) -> list[str]:
    """
    返回按优先级排列的去重技能目录候选回退链（兼容开发态、打包态与旧版相对路径配置）：
    1. 显式配置的 skills.dir：
       - 绝对路径直接加入；
       - 相对路径（如旧配置 "skills"）优先相对 config_path 所在目录解析，再相对 backend 目录解析；
    2. 打包态优先考虑用户数据目录（config_path 同级 skills/，供种子初始化与用户扩展）；
    3. 后端内置技能目录 default_skills_dir()（开发态仓库 skills/ 或打包态 resources/backend/skills）；
    4. 打包态只读默认模板目录 resources/defaults/skills。
    """
    candidates: list[str] = []
    seen: set[str] = set()

    def _add(p: Optional[str]) -> None:
        if not p:
            return
        norm = os.path.abspath(p)
        key = os.path.normcase(norm)
        if key not in seen:
            seen.add(key)
            candidates.append(norm)

    cfg_dir = ""
    if isinstance(config_path, str) and config_path.strip():
        cfg_dir = os.path.dirname(os.path.abspath(config_path.strip()))
    cfg_sibling_skills = os.path.join(cfg_dir, "skills") if cfg_dir else ""
    primary = default_skills_dir()
    packaged_defaults = packaged_defaults_skills_dir()
    is_packaged_layout = os.path.isdir(packaged_defaults)

    raw_cfg = configured_dir.strip() if isinstance(configured_dir, str) else ""
    if raw_cfg:
        if os.path.isabs(raw_cfg):
            _add(raw_cfg)
        else:
            # 相对路径优先按配置目录解析（如 %APPDATA%/XiaoYuErPet/skills），再按 backend 目录解析
            if cfg_dir:
                _add(os.path.join(cfg_dir, raw_cfg))
            _add(os.path.join(os.path.dirname(os.path.abspath(__file__)), raw_cfg))
            _add(raw_cfg)

    if is_packaged_layout:
        # 打包态优先用户数据目录（可写且支持补种），其次 resources/backend/skills，最后 resources/defaults/skills
        _add(cfg_sibling_skills)
        _add(primary)
        _add(packaged_defaults)
    else:
        # 开发态优先仓库根目录 skills/，若不存在再回退到 config 同级 skills/
        if os.path.isdir(primary):
            _add(primary)
            _add(cfg_sibling_skills)
        else:
            _add(cfg_sibling_skills)
            _add(primary)
        _add(packaged_defaults)

    return candidates


def resolve_skills_dir(configured_dir: str = "", *, config_path: Optional[str] = None) -> str:
    """
    智能解析首选技能目录，兼容开发态与打包态（resources/backend/）：
    1. 显式配置的 skills.dir 若存在则优先使用；相对路径优先相对 config_path 目录解析；
    2. 打包态优先用户数据目录（%APPDATA%/XiaoYuErPet/skills），可自动从内置源补种；
    3. 开发态仓库根目录 skills/ 若存在则使用；
    4. 兜底到 resources/backend/skills 或 resources/defaults/skills。
    """
    candidates = resolve_skills_dir_candidates(configured_dir, config_path=config_path)
    if not candidates:
        return default_skills_dir()

    raw_cfg = configured_dir.strip() if isinstance(configured_dir, str) else ""
    if raw_cfg:
        # 若显式配置的目录已存在，直接返回
        for cand in candidates:
            if os.path.isdir(cand):
                return cand
        # 若都不存在，返回第一个候选（供后续补种或回退）
        return candidates[0]

    # 无显式配置时：优先已有目录，其次可创建补种的用户数据目录
    for cand in candidates:
        if os.path.isdir(cand):
            return cand
    if isinstance(config_path, str) and config_path.strip():
        cfg_sibling = os.path.join(os.path.dirname(os.path.abspath(config_path.strip())), "skills")
        if os.path.isdir(packaged_defaults_skills_dir()) or os.path.isdir(default_skills_dir()):
            return cfg_sibling
    return candidates[0]


_SEED_SKIP_NAMES = frozenset({"__pycache__", ".DS_Store", "Thumbs.db", "pet_token.txt"})
_SEED_SKIP_EXTS = frozenset({".pyc", ".pyo", ".log"})


def _resolve_seed_source_dir(source_dir: Optional[str] = None) -> str:
    if source_dir:
        return os.path.realpath(source_dir)
    # 依次查找 resources/backend/skills（或开发态 skills/）与 resources/defaults/skills，优先包含有效技能的目录
    primary = default_skills_dir()
    packaged_defaults = packaged_defaults_skills_dir()
    for cand in (primary, packaged_defaults):
        if _dir_has_skills(cand):
            return os.path.realpath(cand)
    for cand in (primary, packaged_defaults):
        if os.path.isdir(cand):
            return os.path.realpath(cand)
    return os.path.realpath(primary)


def load_skills_with_fallback(
    configured_dir: str = "",
    *,
    config_path: Optional[str] = None,
) -> tuple[SkillRegistry, str]:
    """
    按回退链加载技能：
    1. 尝试首选目录（并在合适时幂等补种内置技能到用户数据目录）；
    2. 若首选目录为空或不存在，依次回退到后端内置 skills/ 与 defaults/skills/；
    3. 记录已加载技能名称列表，避免打包态静默降级为 0 技能。
    """
    candidates = resolve_skills_dir_candidates(configured_dir, config_path=config_path)
    if not candidates:
        candidates = [default_skills_dir()]

    seed_source = _resolve_seed_source_dir()
    seed_source_norm = os.path.normcase(os.path.realpath(seed_source)) if seed_source else ""
    last_dir = candidates[0]

    for idx, cand in enumerate(candidates):
        last_dir = cand
        cand_norm = os.path.normcase(os.path.realpath(cand)) if os.path.exists(cand) else os.path.normcase(os.path.abspath(cand))
        # 对首个候选目录（通常是用户数据目录 skills/）尝试幂等补种内置技能
        if idx == 0 and seed_source and os.path.isdir(seed_source) and cand_norm != seed_source_norm:
            try:
                seed_builtin_skills(cand, source_dir=seed_source)
            except OSError as exc:
                log.warning("failed to seed builtin skills into %s: %s", cand, exc)

        reg = SkillRegistry.from_directory(cand)
        if reg.count > 0:
            loaded_names = sorted(m.id for m in reg.list_manifests())
            if idx > 0:
                log.warning(
                    "skills fallback succeeded: loaded %d skill(s) from %s (primary %s had none): %s",
                    reg.count,
                    cand,
                    candidates[0],
                    loaded_names,
                )
            else:
                log.info("skills loaded (%d) from %s: %s", reg.count, cand, loaded_names)
            return reg, cand

    empty = SkillRegistry()
    log.warning("no skills loaded after trying fallback chain: %s", candidates)
    return empty, last_dir


def seed_builtin_skills(target_dir: str, source_dir: Optional[str] = None) -> list[str]:
    """
    幂等补种内置技能到目标技能目录（如 %APPDATA%/XiaoYuErPet/skills）：
    - 仅在目标文件不存在时复制，绝不覆盖用户已有文件或配置；
    - 仅复制合法技能子目录下的常规文件，跳过缓存/日志/密钥文件。
    """
    if not target_dir:
        return []
    src_root = _resolve_seed_source_dir(source_dir)
    if not os.path.isdir(src_root):
        return []
    dst_root = os.path.realpath(target_dir)
    if os.path.normcase(src_root) == os.path.normcase(dst_root):
        return []

    os.makedirs(dst_root, exist_ok=True)
    copied: list[str] = []
    for entry_name in sorted(os.listdir(src_root)):
        if entry_name.startswith((".", "_")) or entry_name in _SEED_SKIP_NAMES:
            continue
        src_folder = os.path.realpath(os.path.join(src_root, entry_name))
        if not os.path.isdir(src_folder):
            continue
        if not os.path.isfile(os.path.join(src_folder, "skill.json")):
            continue
        dst_folder = os.path.join(dst_root, entry_name)
        os.makedirs(dst_folder, exist_ok=True)
        for fname in sorted(os.listdir(src_folder)):
            if fname in _SEED_SKIP_NAMES or fname.startswith("."):
                continue
            if fname.lower() == "config" + ".json":
                continue
            _, ext = os.path.splitext(fname)
            if ext.lower() in _SEED_SKIP_EXTS:
                continue
            src_file = os.path.join(src_folder, fname)
            dst_file = os.path.join(dst_folder, fname)
            if os.path.isfile(src_file) and not os.path.exists(dst_file):
                shutil.copy2(src_file, dst_file)
                copied.append(dst_file)
    if copied:
        log.info("seeded %d missing builtin skill file(s) into %s", len(copied), dst_root)
    return copied


def extract_skill_call_from_done(done: Mapping[str, Any]) -> Optional[tuple[str, dict[str, Any], str]]:
    """
    从云端 done 帧中提取技能调用：
    支持 done["skill"] 或 done["skill_call"]，格式：
      {"skill_id": "tell_time", "args": {...}, "reason": "..."}
    （兼容字段名 "skill" / "id" 作为 skill_id 别名）。
    """
    raw = done.get("skill") or done.get("skill_call")
    if not isinstance(raw, Mapping):
        return None
    skill_id = raw.get("skill_id") or raw.get("skill") or raw.get("id")
    if not isinstance(skill_id, str) or not skill_id.strip():
        return None
    args = raw.get("args")
    if args is None:
        norm_args: dict[str, Any] = {}
    elif isinstance(args, Mapping):
        norm_args = dict(args)
    else:
        return None
    reason = str(raw.get("reason") or "")
    return skill_id.strip(), norm_args, reason
