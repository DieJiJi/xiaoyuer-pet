"""
AstrBot 本人回复接入模块（提取自包1第二段，已对齐 bridge_server.py 事件接口）。

职责：
1. 将 WebSocket 桥的 session_id 映射为 AstrBot unified_msg_origin (UMO)，与 QQ 私聊共享历史与人格。
2. 追加 [[META:{...}]] 控制协议提示词，流式切句并拦截控制标签防泄漏。
3. 产出与 bridge_server.py 完全一致的 Delta / Done (含 Action) 事件对象。
"""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

try:
    from .bridge_server import (
        ACTION_TYPE_OPEN_APP,
        DEFAULT_EMOTION,
        EMOTIONS,
        Action,
        Delta,
        Done,
        ReplyEvent,
    )
except ImportError:
    from bridge_server import (  # type: ignore[no-redef]
        ACTION_TYPE_OPEN_APP,
        DEFAULT_EMOTION,
        EMOTIONS,
        Action,
        Delta,
        Done,
        ReplyEvent,
    )

logger = logging.getLogger("astrbot_plugin_local_node.reply")

VALID_EMOTIONS: frozenset[str] = EMOTIONS

# 匹配末尾 [[META:{...}]] 控制块
_META_TAG_RE = re.compile(r"\[\[META:\s*(\{.*?\})\s*\]\]", re.DOTALL)
# 非法软件名字符（防路径穿越与命令注入）
_UNSAFE_APP_CHARS_RE = re.compile(r'[/\\:;&|$><`"\'\r\n]')
# 句末标点切分（保留标点与紧随的右引号/右括号）
_SENTENCE_END_CHARS = frozenset("。！？!?；;\n")
_CLOSING_PUNCT = frozenset("”’\"')）】》」』~～")

# 附加到小鱼儿人格末尾的极简控制协议（不覆盖原人格）
_BRIDGE_PROTOCOL_PROMPT = """
[桌宠输出协议 - 仅对系统生效，不要在正文提及]
1. 正常用你自己的口吻回复，回复适合语音朗读，自然简短。
2. 在整段回复的最后单独追加一行元数据标签：
   [[META:{"emotion":"<情绪>"}]]
   其中 <情绪> 必须且只能是以下之一：happy、sleepy、calm、excited、sad。
3. 本地软件与技能触发规则（重要，严禁假装成功）：
   - 只有当对方明确要求你打开某个电脑软件，且你决定帮他打开时，才在同一个标签里增加 "open_app" 字段，例如：
     [[META:{"emotion":"happy","open_app":"微信"}]]
   - 只有当对方明确要求你关闭某个电脑软件（含后台进程），且你决定帮他关闭时，才在同一个标签里增加 "close_app" 或 "skill" 字段，例如：
     [[META:{"emotion":"calm","close_app":"豆包"}]]
     或 [[META:{"emotion":"calm","skill":{"skill_id":"close_app","args":{"name":"豆包"},"reason":"主人要求关闭豆包"}}]]
   - 只是闲聊提到软件名、或你不打算执行时，绝对不要输出 "open_app" / "close_app" / "skill" 字段。
4. 失败诚实性与防幻觉红线（必须严格遵守）：
   - 你的回复文本发送在本地技能执行之前，且打开/关闭软件属于敏感技能，需要主人在桌面点击确认后才会真正执行。
   - **严禁在没有本地技能执行结果时宣称应用已打开或已关闭**：在你尚未收到本地技能执行成功的确认结果（`skill_result`）前，绝对不要在正文里说“已经关掉了”“已经帮你打开了”“已经搞定了”；若你要通过 `META` 发起请求，只能说“我来发关闭/打开请求，请在桌面上确认一下”。
   - **未在本地执行的命令类请求必须说明无法确认**：如果对方说出类似“打开/关闭/最小化/切换某软件”的控制指令，但该语句在没有本地执行结果的情况下直接到达云端（且你未发起可确认的技能请求或无法确认本地是否执行），你**必须诚实说明自己无法确认应用是否已打开或已关闭**（例如“我这边没法确认有没有帮你关掉/打开哦，请检查一下本地技能或应用白名单设置”），绝不允许假装已经执行完成。
   - 如果对方请求的操作没有对应的本地技能，必须诚实说明自己现在还做不到，严禁编造或假装已经执行成功。
""".strip()

# 情绪关键词兜底表（仅在模型未附带合法 emotion 时生效）
_EMOTION_FALLBACK_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("sleepy", ("困", "好困", "想睡", "晚安", "打哈欠", "眯一会", "睡觉", "zzz", "迷糊")),
    ("excited", ("太棒了", "冲呀", "哇塞", "绝了", "超开心", "好耶", "芜湖", "激动", "迫不及待")),
    ("sad", ("难过", "伤心", "委屈", "呜呜", "叹气", "抱歉", "对不起", "失落", "不开心", "心疼")),
    ("happy", ("哈哈", "嘻嘻", "开心", "高兴", "喜欢", "嘿嘿", "真好", "太好了", "愉快", "笑死")),
)


@dataclass
class ReplyBridgeConfig:
    """AstrBot 对接桥配置。"""

    # 与 QQ 私聊互通的目标 UMO 构成："{qq_platform_id}:FriendMessage:{owner_qq}"
    owner_qq: str = ""
    qq_platform_id: str = "aiocqhttp"
    # 若已知完整 UMO（例如自定义适配器 ID），可直接填写，优先级高于 owner_qq
    owner_umo_override: str = ""
    # 默认人格 ID（留空则优先使用当前会话绑定人格或 AstrBot 默认人格）
    persona_id: str = ""
    # 流式切句最小字符数（过短的语气词合并到下一句，降低 TTS 碎片感）
    min_sentence_len: int = 4
    # 可选软件白名单（小写匹配）；为空集合时不限制名称（由本地端白名单兜底）
    allowed_apps: set[str] = field(default_factory=set)
    # 历史写入开关（设为 True 即可与 QQ 私聊共享上下文）
    persist_history: bool = True
    # 可选外部长期记忆注入回调：async (umo, user_text) -> str
    memory_hook: Callable[[str, str], Awaitable[str]] | None = None


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def infer_emotion(text: str) -> str:
    """当模型未提供合法 emotion 时，从干净正文轻量推断，未命中默认 calm。"""
    lowered = text.lower()
    for emotion, keywords in _EMOTION_FALLBACK_RULES:
        if any(kw in lowered for kw in keywords):
            return emotion
    if text.count("!") + text.count("！") >= 2:
        return "excited"
    return DEFAULT_EMOTION


def sanitize_open_app(name: Any, allowed_apps: set[str] | None = None) -> str | None:
    """校验并清洗 open_app 名称，不合法则返回 None。"""
    if not isinstance(name, str):
        return None
    cleaned = name.strip()
    if not cleaned or len(cleaned) > 64:
        return None
    if _UNSAFE_APP_CHARS_RE.search(cleaned):
        return None
    if allowed_apps:
        normalized_allow = {item.strip().lower() for item in allowed_apps if item.strip()}
        if cleaned.lower() not in normalized_allow:
            logger.warning("open_app=%r 不在云端白名单内，已拦截", cleaned)
            return None
    return cleaned


def parse_meta_full(
    full_text: str,
    allowed_apps: set[str] | None = None,
) -> tuple[str, str, Action | None, dict[str, Any] | None]:
    """
    从完整回复中剥离 [[META:{...}]]，返回 (clean_text, emotion, Action | None, skill | None)。
    支持：
    - open_app -> Action(type="open_app", name=...)
    - close_app -> skill={"skill_id": "close_app", "args": {"name": ...}}
    - skill -> {"skill_id": ..., "args": {...}, "reason": ...}
    解析失败时 emotion 自动降级为文本推断或 calm，action/skill 为 None。
    """
    raw_meta_json: str | None = None
    matches = list(_META_TAG_RE.finditer(full_text))
    if matches:
        # 若模型意外输出多个标签，以最后一个为准
        raw_meta_json = matches[-1].group(1)

    clean_text = _META_TAG_RE.sub("", full_text).strip()
    # 兜底清理流结束时残留的未闭合 [[META:... 碎片
    if "[[META:" in clean_text:
        clean_text = clean_text.split("[[META:", 1)[0].strip()

    emotion: str | None = None
    action: Action | None = None
    skill: dict[str, Any] | None = None

    if raw_meta_json:
        try:
            payload = json.loads(raw_meta_json)
            if isinstance(payload, dict):
                raw_emotion = payload.get("emotion")
                if isinstance(raw_emotion, str) and raw_emotion.strip().lower() in VALID_EMOTIONS:
                    emotion = raw_emotion.strip().lower()
                app_name = sanitize_open_app(payload.get("open_app"), allowed_apps)
                if app_name:
                    action = Action(type=ACTION_TYPE_OPEN_APP, name=app_name)

                raw_skill = payload.get("skill") or payload.get("skill_call")
                if isinstance(raw_skill, dict):
                    sid = raw_skill.get("skill_id") or raw_skill.get("skill") or raw_skill.get("id")
                    sargs = raw_skill.get("args")
                    if isinstance(sid, str) and sid.strip() and (sargs is None or isinstance(sargs, dict)):
                        norm_args = dict(sargs or {})
                        if sid.strip() in ("open_app", "close_app") and "name" in norm_args:
                            checked = sanitize_open_app(norm_args.get("name"), allowed_apps)
                            if not checked:
                                sid = ""
                            else:
                                norm_args["name"] = checked
                        if sid.strip():
                            skill = {"skill_id": sid.strip(), "args": norm_args}
                            if isinstance(raw_skill.get("reason"), str) and raw_skill["reason"].strip():
                                skill["reason"] = raw_skill["reason"].strip()

                if skill is None and "close_app" in payload:
                    close_name = sanitize_open_app(payload.get("close_app"), allowed_apps)
                    if close_name:
                        skill = {
                            "skill_id": "close_app",
                            "args": {"name": close_name},
                            "reason": f"关闭白名单应用：{close_name}",
                        }
        except json.JSONDecodeError:
            logger.warning("META 标签 JSON 解析失败，将回退推断情绪: %s", raw_meta_json)

    if emotion is None:
        emotion = infer_emotion(clean_text)

    return clean_text, emotion, action, skill


def parse_meta_and_clean(
    full_text: str,
    allowed_apps: set[str] | None = None,
) -> tuple[str, str, Action | None]:
    """
    从完整回复中剥离 [[META:{...}]]，返回 (clean_text, emotion, Action | None)。
    解析失败时 emotion 自动降级为文本推断或 calm，action 为 None。
    """
    clean_text, emotion, action, _skill = parse_meta_full(full_text, allowed_apps=allowed_apps)
    return clean_text, emotion, action


class SentenceStreamBuffer:
    """
    流式逐句切分器，带 [[META:...]] 防泄漏挂起机制。
    确保第一句尽快产出供 TTS 播放，同时绝不把末尾控制标签吐进 delta。
    """

    _META_PREFIX = "[[META:"

    def __init__(self, min_sentence_len: int = 4) -> None:
        self._buf = ""
        self._min_len = max(1, min_sentence_len)
        self._in_meta = False

    def feed(self, chunk: str) -> list[str]:
        if not chunk:
            return []
        self._buf += chunk
        if self._in_meta:
            return []

        sentences: list[str] = []

        # 定位可能开启 [[META: 的 '['
        safe_end = self._find_safe_end(self._buf)
        safe_text = self._buf[:safe_end]
        tail_hold = self._buf[safe_end:]

        if safe_text:
            emitted, remainder = self._split_sentences(safe_text)
            sentences.extend(emitted)
            self._buf = remainder + tail_hold
        return sentences

    def flush(self) -> list[str]:
        """流结束时剥离控制标签并吐出最后残留的干净句子。"""
        if not self._buf:
            return []
        cleaned = _META_TAG_RE.sub("", self._buf)
        if "[[META:" in cleaned:
            cleaned = cleaned.split("[[META:", 1)[0]
        cleaned = cleaned.strip()
        self._buf = ""
        return [cleaned] if cleaned else []

    def _find_safe_end(self, text: str) -> int:
        """
        返回可安全切句的右边界：
        - 已出现完整 '[[META:'：标记进入 meta 态，其前内容仍可安全切分；
        - 末尾出现 '[[META:' 的任意前缀（如 '[', '[[', '[[M'...）：暂留该后缀不切分。
        """
        meta_idx = text.find(self._META_PREFIX)
        if meta_idx != -1:
            self._in_meta = True
            return meta_idx

        max_prefix = min(len(self._META_PREFIX) - 1, len(text))
        for k in range(max_prefix, 0, -1):
            if self._META_PREFIX.startswith(text[-k:]):
                return len(text) - k
        return len(text)

    def _split_sentences(self, text: str) -> tuple[list[str], str]:
        out: list[str] = []
        start = 0
        n = len(text)
        i = 0
        while i < n:
            ch = text[i]
            if ch in _SENTENCE_END_CHARS:
                end = i + 1
                # 合并连续标点与右引号/括号（如 "？！"、"……"、"。”"）
                while end < n and (text[end] in _SENTENCE_END_CHARS or text[end] in _CLOSING_PUNCT):
                    end += 1
                candidate = text[start:end].strip()
                if len(candidate) >= self._min_len:
                    out.append(candidate)
                    start = end
                i = end
            else:
                i += 1
        return out, text[start:]


class AstrBotReplyBridge:
    """将 WebSocket 桥的 generate_reply 接入 AstrBot 本人（人格 + 会话历史 + 流式 LLM）。"""

    def __init__(self, context: Any, config: ReplyBridgeConfig | None = None) -> None:
        self.context = context
        self.config = config or ReplyBridgeConfig()
        self._umo_locks: dict[str, asyncio.Lock] = {}

    def _get_lock(self, umo: str) -> asyncio.Lock:
        lock = self._umo_locks.get(umo)
        if lock is None:
            lock = asyncio.Lock()
            self._umo_locks[umo] = lock
        return lock

    def resolve_umo(self, session_id: str | None) -> str:
        """
        把桥协议的 session_id 映射为 AstrBot unified_msg_origin (UMO)，
        使桌宠与 QQ 私聊共享同一条会话历史。
        """
        sid = (session_id or "").strip()

        # 1) 调用方已直接传完整 UMO（如 "aiocqhttp:FriendMessage:123456789"）
        if sid.count(":") >= 2:
            return sid

        # 2) 默认会话 -> 映射到主人 QQ 私聊 UMO
        if not sid or sid in {"default", "pet", "desktop"}:
            if self.config.owner_umo_override:
                return self.config.owner_umo_override
            if self.config.owner_qq:
                return f"{self.config.qq_platform_id}:FriendMessage:{self.config.owner_qq}"
            return "local_node:FriendMessage:default"

        # 3) 传入纯数字 QQ 号 -> 拼装 QQ 私聊 UMO
        if sid.isdigit():
            return f"{self.config.qq_platform_id}:FriendMessage:{sid}"

        # 4) 其他自定义会话 ID
        return f"local_node:FriendMessage:{sid}"

    def _get_conv_manager(self) -> Any:
        # 兼容 AstrBot v4.30+ (conversations) 与旧版 (conversation_manager)
        return getattr(self.context, "conversations", None) or getattr(
            self.context, "conversation_manager", None
        )

    async def _load_conversation(self, umo: str) -> tuple[str | None, list[dict[str, Any]], str | None]:
        """读取当前会话 cid、历史消息列表与会话绑定人格 ID。"""
        conv_mgr = self._get_conv_manager()
        if conv_mgr is None:
            return None, [], None

        cid = await _maybe_await(conv_mgr.get_curr_conversation_id(umo))
        if not cid and hasattr(conv_mgr, "new_conversation"):
            cid = await _maybe_await(conv_mgr.new_conversation(umo))
        if not cid:
            return None, [], None

        conv = await _maybe_await(conv_mgr.get_conversation(umo, cid))
        if conv is None:
            return cid, [], None

        raw_history = getattr(conv, "history", None)
        history: list[dict[str, Any]] = []
        if isinstance(raw_history, str) and raw_history.strip():
            try:
                parsed = json.loads(raw_history)
                if isinstance(parsed, list):
                    history = parsed
            except json.JSONDecodeError:
                logger.warning("会话历史 JSON 解析失败，将使用空历史: umo=%s cid=%s", umo, cid)
        elif isinstance(raw_history, list):
            history = list(raw_history)

        conv_persona_id = getattr(conv, "persona_id", None)
        return cid, history, conv_persona_id

    async def _save_turn(
        self,
        umo: str,
        cid: str | None,
        history: list[dict[str, Any]],
        user_text: str,
        assistant_clean_text: str,
    ) -> None:
        """将干净的一轮对话写回 AstrBot 会话历史，保证与 QQ 私聊互通且不污染标签。"""
        if not self.config.persist_history or not cid:
            return
        conv_mgr = self._get_conv_manager()
        if conv_mgr is None:
            return

        new_history = list(history)
        new_history.append({"role": "user", "content": user_text})
        new_history.append({"role": "assistant", "content": assistant_clean_text})

        try:
            # 优先走 update_conversation（v3 / v4 均通用）
            if hasattr(conv_mgr, "update_conversation"):
                await _maybe_await(
                    conv_mgr.update_conversation(
                        unified_msg_origin=umo,
                        conversation_id=cid,
                        history=new_history,
                    )
                )
        except TypeError:
            # 部分旧版本要求 history 为 JSON 字符串
            await _maybe_await(
                conv_mgr.update_conversation(
                    unified_msg_origin=umo,
                    conversation_id=cid,
                    history=json.dumps(new_history, ensure_ascii=False),
                )
            )
        except Exception as exc:
            logger.exception("写回 AstrBot 会话历史失败: %s", exc)

    async def _resolve_persona_prompt(self, umo: str, conv_persona_id: str | None) -> str:
        """按优先级解析小鱼儿人格：会话绑定人格 > 插件配置人格 > AstrBot 默认人格。"""
        pm = getattr(self.context, "persona_manager", None)
        if pm is None:
            return ""

        target_pid = conv_persona_id or self.config.persona_id
        if target_pid and target_pid != "[%NONE]":
            try:
                persona = await _maybe_await(pm.get_persona(target_pid))
                prompt = getattr(persona, "system_prompt", None) or (
                    persona.get("prompt") if isinstance(persona, dict) else ""
                )
                if prompt:
                    return str(prompt)
            except Exception as exc:
                logger.warning("读取指定人格 %s 失败，尝试回退默认人格: %s", target_pid, exc)

        # 回退到 AstrBot 默认人格（兼容 v3 / v4）
        for method_name in ("get_default_persona_v3", "get_default_persona"):
            fn = getattr(pm, method_name, None)
            if fn is None:
                continue
            try:
                sig = inspect.signature(fn)
                persona = (
                    await _maybe_await(fn(umo=umo))
                    if "umo" in sig.parameters
                    else await _maybe_await(fn())
                )
                prompt = getattr(persona, "system_prompt", None) or (
                    persona.get("prompt") if isinstance(persona, dict) else ""
                )
                if prompt:
                    return str(prompt)
            except Exception:
                continue
        return ""

    async def _stream_llm(
        self,
        umo: str,
        prompt: str,
        contexts: list[dict[str, Any]],
        system_prompt: str,
    ) -> AsyncGenerator[str, None]:
        """调用 AstrBot 当前会话 LLM Provider，优先流式，不支持时自动降级为非流式。"""
        provider = None
        get_provider = getattr(self.context, "get_using_provider", None)
        if get_provider is not None:
            try:
                provider = get_provider(umo=umo)
            except TypeError:
                provider = get_provider()

        if provider is None:
            raise RuntimeError(f"当前会话 {umo} 没有可用的 LLM Provider")

        # 主路径：Provider 流式接口
        if hasattr(provider, "text_chat_stream"):
            got_chunk = False
            fallback_final_text = ""
            async for resp in provider.text_chat_stream(
                prompt=prompt,
                session_id=umo,
                contexts=contexts,
                system_prompt=system_prompt,
            ):
                is_chunk = getattr(resp, "is_chunk", None)
                piece = getattr(resp, "completion_text", None) or ""
                if is_chunk is True:
                    got_chunk = True
                    if piece:
                        yield piece
                elif is_chunk is False:
                    # 某些 Provider 在流尾会额外吐一个汇总包，若已消费过增量 chunk 则跳过防重复
                    fallback_final_text = piece
                else:
                    # 无 is_chunk 属性的旧实现直接视为增量片段
                    got_chunk = True
                    if piece:
                        yield piece
            if not got_chunk and fallback_final_text:
                yield fallback_final_text
            return

        # 降级路径 1：v4.5.7+ context.llm_generate
        if hasattr(self.context, "llm_generate") and hasattr(
            self.context, "get_current_chat_provider_id"
        ):
            provider_id = await _maybe_await(self.context.get_current_chat_provider_id(umo=umo))
            resp = await self.context.llm_generate(
                chat_provider_id=provider_id,
                prompt=prompt,
                contexts=contexts,
                system_prompt=system_prompt,
            )
            text = getattr(resp, "completion_text", "") or ""
            if text:
                yield text
            return

        # 降级路径 2：provider.text_chat
        resp = await provider.text_chat(
            prompt=prompt,
            session_id=umo,
            contexts=contexts,
            system_prompt=system_prompt,
        )
        text = getattr(resp, "completion_text", "") or ""
        if text:
            yield text

    async def generate_reply(
        self,
        text: str,
        session_id: str = "default",
    ) -> AsyncIterator[ReplyEvent]:
        """
        对齐 bridge_server.py 的 ReplyHandler 接口，产出标准事件对象：
          - Delta(text="<单句文本>")（0..N 次）
          - Done(emotion="<emotion>", action=None | Action(type="open_app", name="..."))（1 次）
        """
        user_text = (text or "").strip()
        if not user_text:
            yield Done(emotion=DEFAULT_EMOTION, action=None)
            return

        umo = self.resolve_umo(session_id)
        async with self._get_lock(umo):
            cid, history, conv_persona_id = await self._load_conversation(umo)
            persona_prompt = await self._resolve_persona_prompt(umo, conv_persona_id)

            extra_memory = ""
            if self.config.memory_hook is not None:
                try:
                    extra_memory = (await self.config.memory_hook(umo, user_text)).strip()
                except Exception as exc:
                    logger.warning("memory_hook 执行失败，已忽略: %s", exc)

            prompt_parts = [p for p in (persona_prompt.strip(), extra_memory, _BRIDGE_PROTOCOL_PROMPT) if p]
            system_prompt = "\n\n".join(prompt_parts)

            splitter = SentenceStreamBuffer(min_sentence_len=self.config.min_sentence_len)
            raw_chunks: list[str] = []

            async for piece in self._stream_llm(
                umo=umo,
                prompt=user_text,
                contexts=history,
                system_prompt=system_prompt,
            ):
                raw_chunks.append(piece)
                for sentence in splitter.feed(piece):
                    yield Delta(text=sentence)

            for tail_sentence in splitter.flush():
                yield Delta(text=tail_sentence)

            full_raw = "".join(raw_chunks)
            clean_text, emotion, action, skill = parse_meta_full(
                full_raw,
                allowed_apps=self.config.allowed_apps or None,
            )

            if clean_text:
                await self._save_turn(umo, cid, history, user_text, clean_text)

            yield Done(emotion=emotion, action=action, skill=skill)
