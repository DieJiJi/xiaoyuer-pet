# 小鱼儿桌宠 技能系统与打包设计文档（Phase 1 架构设计）

> 本文档仅定义协议、目录格式、权限边界与打包方案，不包含技能执行代码。
> 核心红线与项目安全边界保持一致：**云端大脑与本地受控执行严格分离；绝不分裂人格，绝不引入 `shell=True`，支付/系统设置/文件删除永久禁止。**

---

## 1. 总体架构与职责边界

```text
+---------------------------+        WSS (Token 鉴权)        +-------------------------------+
|     云端 AstrBot 大脑      | <============================> | 本地语音与技能桥 voice_service |
| - 人格 / 记忆 / 情绪账本    |  delta / done / skill_call     | - VAD / ASR / GPT-SoVITS TTS  |
| - 技能注册表 & LLM Tool    |  skill_register / skill_result | - 技能权限门控 & 审计日志      |
+---------------------------+                                +---------------+---------------+
                                                                             |
                                                            ws://127.0.0.1:18766 (本地壳 WS)
                                                                             v
                                                             +-------------------------------+
                                                             |   Electron 透明桌宠壳 / 平板   |
                                                             | - 2D 透明 WebM 状态机 & PNG   |
                                                             | - 敏感技能桌面确认弹层（仅PC） |
                                                             +-------------------------------+
```

三条通信边界清晰隔离：
1. **云端桥（`bridge_server.py` <-> `voice_service.py`）**：负责对话文本流、情绪、动作触发与技能调用（`skill_call` / `skill_result`），强制 Bearer Token 鉴权。
2. **本地壳通道（`shell_ws.py` <-> `shell/web/*`）**：保持轻量与最小权限，只负责广播视觉状态（`state` / `emotion` / `level` / `motion`）以及接收轻量交互回执（`mic`、`skill_confirm_reply`），**永远不直接执行系统命令或暴露任意执行接口给渲染层**。
3. **本地技能执行层（未来 Phase 2 在 `voice_service.py` 旁独立模块 `skill_runtime.py`）**：统一校验 `skill.json`、权限等级、参数 Schema、冷却与超时；所有本地能力必须通过显式注册表白名单。

---

## 2. 本地技能桥协议（Local Skill Bridge Protocol）

在保持现有 `bridge_server.py` 的 `chat` / `delta` / `done` 协议完全向后兼容的前提下，扩展以下 JSON 帧类型：

### 2.1 能力声明握手（Local -> Cloud）

本地端连通云端桥后发送已启用技能摘要（不含本地路径与密钥）：

```json
{
  "type": "skill_register",
  "protocol": 1,
  "client_id": "pc-main",
  "motion_pack": "sample",
  "available_motions": ["idle", "happy", "sad", "sleepy", "excited", "calm"],
  "skills": [
    {
      "id": "play_motion",
      "version": "1.0.0",
      "tier": "expression",
      "description": "触发桌宠播放指定情绪或命名动作片段",
      "input_schema": {
        "type": "object",
        "properties": {
          "state": { "type": "string" },
          "clip_id": { "type": "string" }
        }
      }
    },
    {
      "id": "open_app",
      "version": "1.0.0",
      "tier": "sensitive",
      "description": "打开本地白名单中的应用",
      "input_schema": {
        "type": "object",
        "required": ["name"],
        "properties": { "name": { "type": "string" } }
      }
    }
  ]
}
```

### 2.2 云端触发动作或技能（Cloud -> Local）

支持两种方式，平滑兼容现有 `done.action`：

1. **轻量表现触发（随 `done` 帧附带，零额外往返）**：
   ```json
   {
     "type": "done",
     "emotion": "happy",
     "motion": { "state": "happy", "clip_id": "emotion_happy_01" },
     "action": { "type": "open_app", "name": "记事本" }
   }
   ```
   - `motion` 属于 `expression` 级，由 `voice_service.py` 转发到 `shell_ws.py`，驱动前端动画状态机切换对应动作或情绪（无对应 WebM 时自动回退 PNG）。
   - 既有 `action: {"type": "open_app", "name": "..."}` 视为内置技能 `open_app` 的快捷别名。

2. **标准命名技能调用（独立 `skill_call` 帧，支持结果回流给 LLM）**：
   ```json
   {
     "type": "skill_call",
     "call_id": "sc_20261225_001",
     "skill": "read_active_window",
     "args": {},
     "reason": "主人问现在打开的是什么软件",
     "timeout_ms": 8000
   }
   ```

### 2.3 桌面确认握手（Local `voice_service` <-> `shell_ws` <-> Electron 壳）

当技能判定为需要桌面确认时：
1. `voice_service` 向本地壳广播确认请求（仅 PC Electron 壳响应，平板只读视图忽略）：
   ```json
   {
     "type": "skill_confirm_request",
     "call_id": "sc_20261225_002",
     "nonce": "random-one-time-token",
     "skill": "open_app",
     "tier": "sensitive",
     "summary": "打开白名单应用：记事本",
     "reason": "主人说帮我打开记事本",
     "expires_in_ms": 15000
   }
   ```
2. 用户在桌面轻弹层点击“允许”或“拒绝”后，壳回传：
   ```json
   {
     "type": "skill_confirm_reply",
     "call_id": "sc_20261225_002",
     "nonce": "random-one-time-token",
     "approved": true
   }
   ```
3. 超时（默认 15 秒）或 `nonce` 不匹配一律按 **拒绝（`denied_timeout` / `denied_invalid`）** 处理。

### 2.4 技能执行结果回传（Local -> Cloud）

```json
{
  "type": "skill_result",
  "call_id": "sc_20261225_001",
  "skill": "read_active_window",
  "ok": true,
  "status": "ok",
  "data": { "title": "XiaoYuErPet - Visual Studio Code" },
  "duration_ms": 18
}
```

标准错误/拒绝状态码：`ok`、`denied_by_policy`、`denied_by_user`、`denied_timeout`、`not_found`、`invalid_args`、`cooldown`、`timeout`、`execution_error`。

---

## 3. 三级权限分层（Permission Tiers）

权限裁决**完全由本地端强制执行**，云端不可越权覆写。

| 层级 | 名称 | 默认策略 | 适用场景示例 | 审计与约束 |
| --- | --- | --- | --- | --- |
| **Tier 0** | `expression`（表现层） | **自动放行（`auto`）** | 切换情绪、播放命名 WebM 动作、显示短暂台词气泡、调整呼吸节奏 | 无系统副作用；非法状态/片段自动降级 |
| **Tier 1** | `read_only`（只读查询） | **可配置（`configurable`）** | 读取当前前台窗口标题、查询本地时间/电量、查询白名单应用列表、读取指定只读笔记摘要 | 本地策略支持全局默认 + 单技能覆写：`auto` / `ask` / `deny`；禁止访问敏感路径与 `config.json` |
| **Tier 2** | `sensitive`（敏感操作） | **必须桌面确认（`confirm`）** | 打开白名单应用（`open_app`）、关闭白名单应用（`close_app`）、写入指定沙箱目录备忘、控制媒体播放等有副作用操作 | 每次调用弹出桌面确认（带倒计时，默认拒绝）；强制记录本地审计日志；**支付、系统设置、删除文件、任意命令行永久禁止（`hard_deny`）** |

> 兼容与权限决策说明：
> - 现有 `whitelist.py` 的 `open_app` 与新增的 `close_app` 均保持严格 `.exe` 绝对路径白名单、`shell=False`、内置黑名单（`cmd.exe` / `powershell.exe` / `taskkill.exe` 等）与冷却机制。
> - **`close_app` 定为 Tier 2 (`sensitive`)**：关闭用户应用（含超时后的进程树终止）会中断用户当前工作并可能造成未保存数据丢失，绝不可归为 `read_only`；必须同时满足“仅限白名单应用 + 桌面确认门控 + 审计日志 + 如实汇报结果”。

---

## 4. 技能目录格式（Skill Folder Format）

本地技能统一放置在项目或用户数据目录的 `skills/` 下，每个技能独立子目录，便于后续扩展与启停：

```text
skills/
  policy.json                   # 本地权限策略（用户配置，不提交密钥）
  play_motion/
    skill.json                  # 技能清单（必填）
    README.md                   # 用途与参数说明
  open_app/
    skill.json
    README.md
  custom_note_reader/
    skill.json
    README.md
    handler.py                  # 可选本地处理器（仅允许声明式白名单加载，严禁动态下载执行）
```

### `skill.json` 清单规范

```json
{
  "schema_version": 1,
  "id": "read_active_window",
  "name": "读取当前窗口标题",
  "version": "0.1.0",
  "tier": "read_only",
  "enabled": true,
  "description": "返回当前激活桌面窗口的标题（只读，不截屏、不读剪贴板）。",
  "timeout_ms": 3000,
  "cooldown_ms": 2000,
  "input_schema": {
    "type": "object",
    "additionalProperties": false,
    "properties": {}
  },
  "output_limits": {
    "max_bytes": 4096
  },
  "runtime": {
    "kind": "builtin",
    "entry": "builtin.read_active_window"
  },
  "motion_hint": {
    "on_start": "thinking",
    "on_success": "calm",
    "on_error": "sad"
  }
}
```

安全校验规则：
- `id` 仅允许 `^[a-z0-9_-]{1,48}$`，防止路径穿越；
- `tier` 必须是 `expression` / `read_only` / `sensitive` 之一，未知值直接拒绝加载；
- `runtime.kind` 初期仅支持 `builtin`（内置白名单处理器）与 `motion`（纯动作映射）；后续若开放本地插件脚本，必须开启显式 `allow_local_scripts: false` 默认关闭开关与 SHA-256 校验；
- 任何技能输出回传云端前做字节上限裁剪（`output_limits.max_bytes`）与敏感字段脱敏（过滤 `sk-` / `Bearer` / `token` 等模式）。

---

## 5. AstrBot 云端注册与调用流程

1. **连接与注册**：
   - 本地 `voice_service.py` 与云端 `bridge_server.py` 建立 WSS 连接后，立即发送 `skill_register` 帧。
   - AstrBot 插件（`local_node` / 桌宠桥插件）接收该会话的 `skills` 列表，并按会话隔离缓存在内存中（断线即失效，避免离线误调用）。
   - 同时保留静态回退配置：若本地未发 `skill_register`，云端仅使用既有 `done.emotion` + `done.action(open_app)`。

2. **LLM Tool / Function Calling 映射**：
   - AstrBot 将 `skill_register` 中每个已启用技能动态投影为 LLM 可见的工具定义（名称前缀 `pet_skill_<id>`，参数复用 `input_schema`，描述附带权限提示如“需主人桌面确认”）。
   - 仅注入 `expression` 与本地策略非 `deny` 的技能，减少提示词冗余与误调用。

3. **调用与回流**：
   - **纯表现类（`expression`）**：随 `done.motion` 或 `skill_call(play_motion)` 异步下发，不阻塞语音播报。
   - **查询/操作类（`read_only` / `sensitive`）**：
     1. LLM 产出工具调用 -> AstrBot 通过桥下发 `skill_call`；
     2. 本地端校验权限（Tier 2 弹出桌面确认）并执行；
     3. 本地回传 `skill_result`；
     4. AstrBot 将 `skill_result` 作为 tool response 喂回 LLM，生成自然口语回复并通过原有 `delta` -> `done` 流式播报给用户。

---

## 6. 桌面端打包与部署计划（Packaging Plan）

目标：**安装包轻量化（< 150 MB）、开箱即用、不捆绑 GB 级语音模型权重、不泄露用户密钥。**

### 6.1 `electron-builder` 轻客户端打包

- **打包目标**：Windows `nsis` 安装包 + `portable` 免安装版（x64）。
- **内置内容**：
  - `shell/main.js`、`shell/preload.js`、`shell/web/`（含默认 PNG 情绪立绘与轻量默认动作包）；
  - 可选 `extraResources` 打包本地 `voice_service` 轻量运行时（嵌入式 Python 或 PyInstaller `--onedir` 构建产物，不含大型模型文件）。
- **严格排除**：
  - 永不打包 `config.json`、`pet_token.txt`、`*.log`、测试音频与模型权重；
  - 运行时配置、缩放状态（`pet-shell-state.json`）、技能策略（`skills/policy.json`）与用户导入的动作包（`motions/`）统一放在 `%APPDATA%\XiaoYuErPet\`，升级客户端不覆盖用户数据。

### 6.2 `GPT-SoVITS` 独立 Sidecar 管理

GPT-SoVITS 依赖 PyTorch / CUDA 与数 GB 模型权重，**不打入 Electron 安装包**，采用外置 Sidecar 模式：

1. **配置与探测**：
   - 在用户配置中记录 `tts.sidecar`（可执行脚本/目录路径、端口默认 `127.0.0.1:9880`、是否随桌宠自启、启动超时秒数）。
   - 启动时先探测 `http://127.0.0.1:9880` 健康状态：若已由用户手动启动（如现有 `start-gptsovits.ps1`），直接复用，不重复拉起。
2. **生命周期管理**：
   - 若配置为托管模式且端口未就绪，Electron 主进程（或本地服务守护进程）以 `shell: false` 拉起配置好的本地启动脚本，重定向日志到 `%APPDATA%\XiaoYuErPet\logs\gptsovits.log`（按大小轮转）。
   - 桌宠退出时仅关闭自己拉起的子进程（`SIGTERM` -> 超时强制结束进程树），不误杀用户外部独立启动的实例。
3. **优雅降级**：
   - 当 GPT-SoVITS 未安装、GPU 显存不足或启动失败时，托盘菜单给出清晰状态提示，并支持降级为：
     - 备选轻量/云端 TTS 适配器（若用户配置）；或
     - 静音模式（仅驱动桌宠动画与字幕/气泡），保证桌宠壳与对话不断链。

### 6.3 分阶段演进路线

- **Phase 1（当前）**：透明 WebM 动作包清单 + 加载器 + 9 态动画状态机 + PNG 优雅回退 + 技能系统与打包设计文档。
- **Phase 2**：实现本地 `skill_runtime.py`（仅内置 `play_motion` 与白名单 `open_app` 迁移 + 桌面确认弹层），接入 `bridge_server.py` 扩展帧。
- **Phase 3**：配置 `shell/package.json` 的 `electron-builder` 构建脚本、托盘内动作包切换/导入入口、以及 GPT-SoVITS sidecar 状态面板。
