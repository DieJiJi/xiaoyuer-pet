# 云端情绪提示词与主人身份排查说明（供云端部署参考）

> 本文档仅记录云端 AstrBot 插件（`astrbot_plugin_local_node`）侧需要调整与核查的内容；本机未改动任何云端文件或密钥配置。

---

## 一、情绪总是 `calm`：云端 `META` 提示词精确改动

### 现象与原因
本地语音日志中几乎每轮回复均为 `emotion: calm`。原因在于当前云端 `astrbot_reply.py` 的 `_BRIDGE_PROTOCOL_PROMPT` 仅列出了候选情绪名称，未引导模型根据语气积极区分情绪，且未提示“避免默认总是选 `calm`”，模型在安全倾向驱动下会频繁输出 `calm`（或漏输 `META` 后回退到 `calm`）。

### 1. `bridge_server.py`（可选但推荐：补充 `shy`）
在云端 `bridge_server.py` 中将 `EMOTIONS` 扩展为包含 `shy`（本地 `voice_service.py`、`shell_ws.py` 和桌宠壳动作包已支持 `shy`）：

```python
EMOTIONS: frozenset[str] = frozenset({"happy", "sleepy", "calm", "excited", "sad", "shy"})
```

### 2. `astrbot_reply.py`：替换 `_BRIDGE_PROTOCOL_PROMPT`
将云端 `astrbot_reply.py` 中的 `_BRIDGE_PROTOCOL_PROMPT` 替换为以下内容（保留原有人格设定，仅加强情绪表达约束与语音友好要求）：

```python
_BRIDGE_PROTOCOL_PROMPT = """
[桌宠输出协议 - 仅对系统生效，不要在正文提及]
1. 正常用你自己的口吻回复，回复适合语音朗读，自然简短；尽量少用颜文字（如 (・_・;)）或特殊符号，以免影响语音合成。
2. 在整段回复的最后单独追加一行元数据标签：
   [[META:{"emotion":"<情绪>"}]]
   其中 <情绪> 必须且只能是以下之一：happy、excited、sad、sleepy、shy、calm。
3. 情绪选择要求（重要，不要默认一直选 calm）：
   - 只有在纯粹陈述、平淡寒暄时才选 calm；
   - 开心、打趣、撒娇、夸奖、答应帮忙时选 happy；
   - 惊喜、起哄、充满干劲、提到奖励或好玩的事时选 excited；
   - 委屈、无奈、道歉、被考住、叹气或遗憾时选 sad；
   - 犯困、打哈欠、晚安、疲惫或劝休息时选 sleepy；
   - 被夸奖、不好意思、傲娇嘴硬、脸红或小声嘀咕时选 shy。
4. 本地软件与技能触发规则（含 `open_app` / `close_app`）：
   - 只有当对方明确要求你打开某个电脑软件，且你决定帮他打开时，才在同一个标签里增加 "open_app" 字段，例如：
     [[META:{"emotion":"happy","open_app":"微信"}]]
   - 只有当对方明确要求你关闭某个电脑软件（包括后台进程），且你决定帮他关闭时，才在同一个标签里增加 "close_app" 或 "skill" 字段，例如：
     [[META:{"emotion":"calm","close_app":"豆包"}]]
     或 [[META:{"emotion":"calm","skill":{"skill_id":"close_app","args":{"name":"豆包"},"reason":"主人要求关闭后台豆包"}}]]
   - 只是闲聊提到软件名、或你不打算执行时，绝对不要输出 "open_app" / "close_app" / "skill" 字段。
5. 失败诚实性与防成功幻觉规则（必须遵守）：
   - 你的文字回复发送在本地执行之前，且打开/关闭白名单应用均为 `sensitive` 级，需主人在桌面确认后才执行。
   - **严禁在无技能结果时宣称应用已关闭/已打开**：在未收到本地技能执行结果（`skill_result`）确认前，绝对不要说“已经帮你关掉了”“已经打开了”；若通过 `META` 发起请求，只能说“好呀，我发起关闭/打开请求了，请在桌面上确认一下哦”。
   - **命令类语句未经本地执行直达云端时，必须说明无法确认**：如果类似“打开/关闭/最小化/切换某软件”的指令在没有本地执行结果的情况下到达云端（未触发本地快速路由或本地未返回执行结果），必须诚实说明“我这边无法确认该应用是否已经打开/关闭，请检查本地技能加载或白名单设置”，严禁编造或假装已关掉/已打开。
   - **无技能必须诚实说明**：若用户要求执行本地没有对应技能的操作，直接坦诚说“我现在还不会这个操作 / 暂时没法帮你直接处理”，严禁口头假装已完成。
   - **失败必须如实反馈**：若后续接入 `skill_result` 回流，当 `ok=false`（如 `not_running`、`not_whitelisted`、`denied_by_user`、`denied_timeout`、`access_denied`、`still_running`）时，必须如实转述真实结果，绝不把失败说成成功。
""".strip()
```

> 注：如果云端暂不改 `bridge_server.py` 的 `EMOTIONS`，可将上述列表中的 `shy` 去掉，仅保留 `happy、excited、sad、sleepy、calm`；本地端已自带 `shy` 与其余情绪的文本启发式兜底。

---

## 二、主人身份认知问题（问名字时回答不知道）

### 现象
语音测试中，小鱼儿知道对方是“主人”，但被问及“我的名字是什么”时回答不知道，说明她可能：
1. 云端 `pet_owner_umo` 未指向主人 QQ 私聊的真实 UMO（导致加载了空会话或另一个独立会话）；或
2. `pet_owner_umo` 正确，但 QQ 私聊近期历史窗口内未出现主人名字，且云端长期记忆 / 人格未把主人姓名注入到 `AstrBotReplyBridge` 的 `system_prompt` 中（注意 `AstrBotReplyBridge` 的 `memory_hook` 默认为 `None`，若 QQ 侧依赖其他记忆插件事件钩子，`bridge` 直接调 `provider.text_chat_stream` 时可能绕过了该插件）。

### 本地侧已确认
- 本地 `voice_service.py` 始终发送配置中稳定的 `bridge.session_id`（默认 `"default"`），不会随机变化。
- 已新增不含密钥的诊断日志：`bridge session_id=...`、`bridge connected ... (session_id=...)` 与 `bridge chat send session_id=...`。

### 云端必查项
1. **`pet_owner_umo` 必须严格等于主人 QQ 私聊 UMO**
   - 格式通常为：`aiocqhttp:FriendMessage:<主人QQ号>`（若使用其他 QQ 适配器，前缀须与 AstrBot 实际平台 ID 完全一致）。
   - 检查 `pet_bridge.py` 启动日志：
     ```
     pet_bridge: 桌宠 WebSocket 对接桥已启动 ws://0.0.0.0:18765 (owner_umo=...)
     ```
     确认括号内**不是** `<default>`，且与 QQ 私聊日志中的 `unified_msg_origin` 逐字一致。
2. **确认历史与长期记忆/人格注入包含主人身份**
   - 检查 `AstrBotReplyBridge._load_conversation(umo)` 读出的 `cid` 和 `len(history)` 是否与 QQ 私聊当前会话一致（若 `len(history) == 0` 或 `cid` 不同，说明 UMO 没对齐）。
   - 检查人格提示词（`persona_prompt`）或 `ReplyBridgeConfig.memory_hook`：确保主人姓名、常用称呼等核心身份信息已写入小鱼儿人格设定，或通过 `memory_hook(umo, user_text)` 注入到 `system_prompt` 中，避免依赖短暂聊天窗口记忆。

### 云端验证步骤（逐步执行）
1. **核对真实 QQ 私聊 UMO**：在 QQ 私聊给小鱼儿发一条消息，查看 AstrBot 日志中的 `unified_msg_origin`（例如 `aiocqhttp:FriendMessage:123456789`）。
2. **核对插件配置与启动日志**：确认 `astrbot_plugin_local_node` 配置项 `pet_owner_umo` 与上一步完全一致；重启/重载插件后在日志确认 `owner_umo=<真实UMO>`。
3. **核对本地 `session_id`**：本地执行：
   ```powershell
   python voice_service.py --config config.json --text "你还记得我的名字吗？"
   ```
   确认本地日志出现 `bridge chat send session_id=default`（或你显式配置的稳定值）。
4. **核对云端处理日志（建议临时打一条 info 日志）**：在云端 `AstrBotReplyBridge.generate_reply` 中打印 `umo`、`cid`、`len(history)`、`bool(extra_memory)` 和解析出的 `emotion`（注意不要打印 token）：
   - 确认 `umo == pet_owner_umo`；
   - 确认 `len(history) > 0`（与 QQ 私聊互通）；
   - 确认 `persona_prompt` 或 `extra_memory` 中包含主人姓名；
   - 确认桌宠回复能正确说出主人名字，且 `emotion` 在不同语气测试（如“太棒了有奖励！”、“我好困晚安”、“你真可爱”）下分别输出 `excited` / `sleepy` / `shy` 或 `happy`，不再全部为 `calm`。
