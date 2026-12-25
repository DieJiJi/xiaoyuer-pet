# 小鱼儿桌宠 技能系统使用与扩展指南（SKILLS-README）

> 本文档说明如何在本地添加自定义技能、权限分层规则，以及云端 AstrBot 通过桥接 META 触发本地技能的协议约定。
> 架构与长期规划详见 [SKILL-SYSTEM-DESIGN.md](./SKILL-SYSTEM-DESIGN.md)。

---

## 1. 技能目录结构

默认扫描项目根目录下的 `skills/`（后续打包为桌面应用时，可在配置 `skills.dir` 中指向用户数据目录，如 `%APPDATA%\XiaoYuErPet\skills`，升级程序不会覆盖你的自定义技能）：

```text
skills/
  open_app/            # 内置（sensitive）：打开白名单应用
    skill.json
    handler.py
  close_app/           # 内置（sensitive）：关闭白名单应用（先优雅关窗，超时后终止进程树）
    skill.json
    handler.py
  tell_time/           # 内置（read_only）：报时
    skill.json
    handler.py
  play_motion/         # 内置（expression）：触发桌宠动作
    skill.json
    handler.py
  system_info/         # 内置（read_only）：查看时间/基础电量/CPU
    skill.json
    handler.py
  my_custom_skill/     # 你可以直接按相同格式添加自己的技能
    skill.json
    handler.py
```

加载规则：
- 启动时 `SkillRegistry` 自动扫描 `skills/` 下的每个子目录（以 `.` 或 `_` 开头的目录会被忽略）；
- 损坏的 `skill.json`、非法权限等级、缺失或语法错误的 `handler.py` 会被自动跳过并输出 `WARNING` 日志，**不会导致桌宠或语音服务崩溃**；
- 设置 `"enabled": false` 可临时禁用某个技能。

---

## 2. 如何添加自己的技能

只需两步：新建目录 + 放入 `skill.json` 与 `handler.py`。

### 2.1 `skill.json` 清单格式

```json
{
  "schema_version": 1,
  "id": "hello_pet",
  "name": "打招呼",
  "version": "1.0.0",
  "description": "向主人发送一句问候。",
  "trigger_phrases": ["打个招呼", "你好呀"],
  "tier": "read_only",
  "entry_type": "python",
  "enabled": true,
  "timeout_ms": 3000,
  "cooldown_ms": 500,
  "default_args": {},
  "input_schema": {
    "type": "object",
    "properties": {
      "target": { "type": "string" }
    }
  }
}
```

字段说明：
| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `id` | 是 | 唯一标识，仅允许 `^[a-z0-9_-]{1,48}$`（防止路径穿越） |
| `name` | 是 | 展示名称（会出现在右键菜单 `技能 ▸` 子菜单中） |
| `description` | 是 | 功能说明（悬停提示及云端工具描述） |
| `trigger_phrases` | 是 | 字符串列表，列出常见口语触发词 |
| `tier` | 是 | 权限等级：`expression` / `read_only` / `sensitive` |
| `entry_type` | 是 | 入口类型，自定义技能填 `"python"` |
| `enabled` | 否 | 默认 `true`，设为 `false` 时跳过加载 |
| `timeout_ms` | 否 | 单次执行超时毫秒数（默认 `5000`，上限 `30000`） |
| `cooldown_ms` | 否 | 冷却时间毫秒数（默认 `0`） |
| `default_args` | 否 | 在右键菜单直接点击时传入的默认参数对象 |
| `input_schema` | 否 | 参数 JSON Schema（供云端 LLM 调用参考） |

### 2.2 `handler.py` 编写规范

`handler.py` 必须提供一个 `run(args)` 函数（如需访问白名单或动作触发器，也可写成 `run(args, ctx)`）：

```python
def run(args: dict) -> dict:
    target = args.get("target") or "主人"
    return {
        "ok": True,
        "status": "ok",
        "message": f"你好呀，{target}！",   # 桌宠顶部气泡短提示
        "speak": f"你好呀，{target}！",     # 可选：简短语音播报文本
        "data": {"target": target},         # 可选：结构化返回数据
    }
```

- 也可以直接返回一个字符串（如 `return "现在天气不错"`），运行时会自动规范化为气泡展示与简短播报；
- 返回的所有文本和字段都会经过自动脱敏（过滤 `Bearer` / `sk-` / `token` / `password`）和字节上限裁剪（默认 4096 字节）。

---

## 3. 权限分层与安全红线

所有权限裁决**完全在本地 `SkillDispatcher` 强制执行**，云端不可绕过或降级权限：

| 层级 (`tier`) | 菜单标签 | 执行策略 | 典型用途 |
| --- | --- | --- | --- |
| `expression` | 表现 | 自动执行 | 播放动作片段、切换情绪、纯界面表现 |
| `read_only` | 只读 | 自动执行 + 记录本地审计日志 | 报时、查看基础电量与 CPU、读取只读摘要 |
| `sensitive` | 需确认 | **必须经过桌面确认弹层**（允许/拒绝，默认 15 秒超时自动拒绝；无桌面壳在线一律拒绝）+ 记录审计日志 | 打开白名单应用（`open_app`）、关闭白名单应用（`close_app`）等有副作用操作 |

> **为什么 `close_app` 定为 `sensitive` 而非 `read_only`？**
> - `read_only` 仅用于无副作用的只读查询；关闭用户正在运行的应用（及后台进程树）属于破坏性操作，可能导致未保存的草稿、编辑内容或对话上下文丢失。
> - 因此 `close_app` 采取**双重防护**：① 严格限制在 `whitelist.apps` 白名单 `.exe` 应用内（复用 `DENY_EXE_NAMES` 黑名单，且永不关闭桌宠自身进程）；② 定为 `sensitive` 层级，每次关闭必须经过桌面确认弹层并写入本地审计日志，云端不可绕过或降级。
> - 执行策略上采用“先 `WM_CLOSE` 优雅关闭顶层窗口 -> 等待超时（或纯后台无窗口驻留）后再通过 Win32 `TerminateProcess` 终止剩余进程树 -> 复核进程是否真实退出”的三段式流程，并如实汇报实际结果。

**永久红线**：
- 绝不提供任意命令行/Shell 执行技能，绝不使用 `shell=True`；
- 绝不自动下载或远程执行未审核脚本；
- 绝不读取或外传 `config.json`、`pet_token.txt` 或任何 API 密钥；
- `open_app` 与 `close_app` 始终复用 `whitelist.py` 的绝对路径 `.exe` 白名单与内置黑名单；
- **失败诚实性（Failure Honesty）**：所有技能处理器严禁在未真正完成操作（如缺少目标参数、无桌面动作通道、应用未运行、权限不足）时返回 `ok: true`；本地语音服务在技能失败且提供 `speak` 时也会如实播报失败原因。

---

## 4. 右键菜单调用说明

右键点击桌宠 -> 悬停 `技能 ▸` 即可展开已注册技能列表：
- 点击 `expression` / `read_only` 技能：直接执行，并在桌宠上方弹出简短结果气泡（如有 `speak` 且本地 TTS 可用，同时简短播报）；
- 点击 `sensitive` 技能：由本地 `voice_service` 下发 `skill_confirm_request`，桌面弹出带倒计时的确认框，点击“允许”才执行，点击“拒绝”或超时自动取消。

---

## 5. 云端 AstrBot META 协议说明

在保持现有 `bridge_server.py` 的 `delta` / `done` 协议完全向后兼容的基础上，云端可以在 `done` 帧中附带 `skill`（或 `skill_call`）字段触发本地技能：

```json
{
  "type": "done",
  "emotion": "happy",
  "action": null,
  "skill": {
    "skill_id": "tell_time",
    "args": {},
    "reason": "主人问现在几点了"
  }
}
```

示例 2：触发 `play_motion`（`expression`，自动执行）

```json
{
  "type": "done",
  "emotion": "happy",
  "action": null,
  "skill": {
    "skill_id": "play_motion",
    "args": { "clip_id": "emotion_happy_01" }
  }
}
```

示例 3：触发 `open_app`（`sensitive`，本地自动弹出桌面确认框）

```json
{
  "type": "done",
  "emotion": "calm",
  "action": null,
  "skill": {
    "skill_id": "open_app",
    "args": { "name": "记事本" },
    "reason": "主人说帮我打开记事本"
  }
}
```

示例 4：触发 `close_app`（`sensitive`，本地弹出桌面确认框；先优雅关窗，超时后终止进程树）

```json
{
  "type": "done",
  "emotion": "calm",
  "action": null,
  "skill": {
    "skill_id": "close_app",
    "args": { "name": "豆包" },
    "reason": "主人要求关闭后台的豆包"
  }
}
```

> **云端防幻觉约定**：当云端在 `done` 帧触发本地技能（尤其是 `open_app` / `close_app` 等需桌面确认的敏感技能）时，模型正文**不得**在未收到本地确认结果前宣称“已经关掉了 / 已经打开了”，而应告知用户“正在发起请求，请在桌面确认”；若用户请求的能力没有对应技能，应诚实说明不会/无法执行。

常见返回状态码（`SkillResult.status`）：
- `ok`：执行成功（仅在本地实测确认完成后返回）
- `not_running`：目标白名单应用当前未在运行（`close_app`）
- `not_whitelisted`：目标应用不在本地白名单中
- `missing_arg`：未指定目标应用名（白名单存在多个应用时）
- `access_denied` / `still_running`：权限不足或仍有残留进程未退出
- `no_shell`：本地桌面动作通道未就绪（`play_motion`）
- `empty_result`：技能处理器未返回有效结果
- `denied_by_user`：用户在桌面确认框点击了拒绝
- `denied_timeout`：桌面确认超时，自动拒绝
- `denied_no_shell`：本地桌面壳未连接，拒绝执行敏感技能
- `not_found`：技能未注册或 ID 非法
- `invalid_args`：参数校验失败
- `cooldown`：技能处于冷却中
- `timeout`：技能执行超时
- `execution_error`：技能内部异常（已捕获并优雅降级）
