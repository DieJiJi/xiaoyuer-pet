# 小鱼儿桌宠（XiaoYuErPet）

> 一个采用**本地快路径 + 可选云端大脑混合架构**的 Windows 开源语音桌面宠物：桌面端负责透明置顶形象、低延迟语音交互与受控本地技能执行；**纯本地模式无需任何云端服务**，云端对话也**不要求**使用 AstrBot / 小鱼儿，任何人都可以实现简单的 WebSocket 桥接协议接入自己的 AI（如 DeepSeek 官方 API、腾讯混元 Hunyuan、任意 OpenAI 兼容接口等）。

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)

---

## 目录

- [功能特性](#功能特性)
- [本地 / 云端混合架构](#本地--云端混合架构)
  - [自定义云端 AI 桥接协议与适配器示例](#自定义云端-ai-桥接协议与适配器示例)
- [环境要求与安装](#环境要求与安装)
- [配置说明](#配置说明)
- [透明 WebM 动作包制作与安装指南](#透明-webm-动作包制作与安装指南)
- [本地语音合成（GPT-SoVITS）配置指南](#本地语音合成gpt-sovits配置指南)
- [技能系统（Skills）](#技能系统skills)
- [应用白名单（Whitelist）](#应用白名单whitelist)
- [隐私与安全](#隐私与安全)
- [致谢与归属（Attribution）](#致谢与归属attribution)
- [已知限制（Limitations）](#已知限制limitations)
- [文档索引](#文档索引)

---

## 功能特性

- **透明无边框置顶桌宠壳（PC + 平板通用前端）**
  - 基于 Electron（`33.2.1`）构建，支持跨不同 DPI 显示器拖拽不缩放变形。
  - **像素级智能鼠标穿透**：透明背景自动穿透到底层桌面或游戏，仅实体角色区域可点击拖拽；支持 `Alt+Shift+C` 切换穿透模式、`Alt+Shift+P` 一键开启**游戏全穿透锁**，打游戏零误触。
  - **双渲染与动作包支持**：支持透明 WebM（VP9 + Alpha）多状态动作包（`idle` / `listening` / `thinking` / `speaking` 及多种情绪）；当本地未放入 `.webm` 片段或解码失败时，自动静默回退至用户自备的 `shell/web/assets/` 静态 PNG 情绪立绘（仓库仅含占位说明，不含受版权保护图片）。
  - **平板伴侣模式**：可将平板作为 Windows 扩展屏直接拖入窗口，或开启本地只读静态页服务，用平板浏览器全屏访问同一套 Web 前端。
- **低延迟全链路语音交互**
  - 麦克风实时采集 + 自适应能量 VAD（短指令自适应静音端点）+ 说话打断（Barge-in）。
  - 可插拔云端 ASR：内置 OpenAI 兼容接口（默认适配硅基流动 `FunAudioLLM/SenseVoiceSmall`）、阿里云百炼 DashScope 实时流式（`paraformer-realtime-v2`）以及离线 `mock` 适配器。
  - 按标点切句 + 外部 **GPT-SoVITS** Sidecar 语音合成与播放队列，实时向桌宠壳推送归一化音量驱动口型。
- **本地快路径（Local Fast-Path）与受控技能系统**
  - 打开/关闭/切换/最小化白名单应用、媒体控制、报时、系统状态查询、触发动作等高频指令在本地毫秒级路由与执行，不依赖云端往返。
  - 敏感技能（如打开/关闭应用）支持强制置顶桌面确认弹窗与口头“确认/取消”语音回应。
- **首次运行向导与一键打包支持**
  - 内置首次运行配置向导（`shell/setup.html`）、用户数据隔离目录（`%APPDATA%\XiaoYuErPet`）以及基于 `electron-builder` + 嵌入式 Python 的 Windows NSIS 安装包构建脚本。

---

## 本地 / 云端混合架构

本项目坚持“**云端管大脑，本地管身体与受控手脚**”的边界设计，同时支持纯本地与云端混合两种运行模式（通过 `config.json` 的 `mode` 切换）：

```text
+-----------------------------------+    WSS (Bearer Token)    +------------------------------------+
|  可选云端大脑（任意 AI 适配器）    | <======================> |   本地语音与技能服务 voice_service  |
| - DeepSeek / 混元 / OpenAI 兼容   | chat / delta / done /    | - VAD / ASR / 本地快路径路由       |
| - 或可选 AstrBot（人格/记忆）     | emotion / action / skill | - 技能权限门控 & 白名单执行        |
+-----------------------------------+                          | - GPT-SoVITS Sidecar TTS 播放队列  |
                                                               +-----------------+------------------+
                                                                                 | ws://127.0.0.1:18766
                                                                                 v
                                                               +------------------------------------+
                                                               |  Electron 透明桌宠壳 / 平板 Web 页  |
                                                               | - 动画状态机 / 口型同步 / 右键菜单 |
                                                               | - 敏感技能桌面确认弹层（仅 PC）     |
                                                               +------------------------------------+
```

| 运行模式 | `config.json` 配置 | 行为说明 |
| :--- | :--- | :--- |
| **纯本地模式（默认）** | `"mode": "local"` | **完全不需要云端服务**，绝不连接云端桥；本地指令走快路径执行，日常闲聊走本地轻量兜底回复与提示音/TTS，开箱即可验证语音、白名单与技能。 |
| **云端混合模式（可选）** | `"mode": "cloud"` + `"bridge.enabled": true` | 本地指令仍优先走低延迟快路径；自由对话与复杂意图经 WebSocket 桥发往你自己的云端 AI 适配器（不限于 AstrBot / 小鱼儿），流式接收分句回复、情绪标签与可选动作/技能调用。 |

### 自定义云端 AI 桥接协议与适配器示例

云端对话**不强制依赖 AstrBot 或小鱼儿**。只要编写一个小型 WebSocket 服务（或直接复用本仓库 [bridge_server.py](./bridge_server.py) 的 `BridgeServer`）并实现以下桥接协议，即可接入任意大模型后端：

- **DeepSeek 官方 API**（OpenAI 兼容接口）
- **腾讯混元（Hunyuan）**（OpenAI 兼容接口）
- **其他任意 OpenAI 兼容服务**（如自建 vLLM / Ollama / OneAPI / 中转站）
- **AstrBot**（可选参考实现，详见 [DEPLOY.md](./DEPLOY.md) 与 [INTEGRATE.md](./INTEGRATE.md)）

#### 1. 鉴权（Auth Token）

- 客户端 `voice_service.py` 通过 `config.json` 的 `bridge.token`（或环境变量 `PET_BRIDGE_TOKEN`，推荐）读取 Token，并在 WebSocket 握手时发送 HTTP 请求头：
  ```http
  Authorization: Bearer <token>
  ```
- 协议服务端 [bridge_server.py](./bridge_server.py) 使用常量时间比对（`hmac.compare_digest`）校验，支持以下任一方式传入：
  1. `Authorization: Bearer <token>`（推荐，客户端默认）
  2. `X-Bridge-Token: <token>`
  3. URL Query：`ws://host:port/?token=<token>`（不建议用于公网，容易被代理日志记录）
- 鉴权失败时，服务端返回 `{"type": "error", "code": "unauthorized", "message": "invalid or missing auth token"}` 并以 WebSocket 关闭码 `4401` 断开连接。

#### 2. 消息格式（JSON 文本帧，UTF-8）

**入站（桌面端 → 适配器）**

| `type` | 字段 | 说明 |
| :--- | :--- | :--- |
| `chat` | `text`（非空字符串）、`session_id`（非空字符串） | 用户语音转写或文本输入，请求流式回复 |
| `pong` | 无 | 回应服务端应用层 `ping` 心跳 |
| `ping` | 无 | 可选；适配器应回应 `{"type": "pong"}` |

**出站（适配器 → 桌面端）**

| `type` | 字段 | 说明 |
| :--- | :--- | :--- |
| `delta` | `text`（字符串） | 流式回复片段，可发送 `0 ~ N` 次，桌面端按标点切句并送入 TTS |
| `done` | `emotion`（字符串）、`action`（对象或 `null`）、`skill`（可选对象） | 本轮回复结束帧，携带情绪、动作或可选技能调用 |
| `error` | `code`（字符串）、`message`（字符串） | 本轮出错通知（如 `unauthorized`、`bad_request`、`reply_failed`） |
| `ping` | `ts`（整数毫秒时间戳） | 可选应用层心跳（建议每 15s 发送，超时 45s；桌面端收到后会自动回 `pong`） |

`done` 帧示例与字段约束：

```json
{
  "type": "done",
  "emotion": "happy",
  "action": { "type": "open_app", "name": "notepad" }
}
```

- **`emotion` 合法取值**：`happy`、`sleepy`、`calm`、`excited`、`sad`（未提供或非法值自动回退为 `calm`）。
- **`action` 合法取值**：`null` 或 `{"type": "open_app", "name": "<白名单应用名>"}`（桌面端仍严格走 `whitelist.py` 白名单与权限确认，云端无法执行任意命令）。
- **`skill`（可选扩展）**：`{"skill_id": "<技能ID>", "args": {}, "reason": "<可选说明>"}`，同样受本地权限等级与桌面确认门控。

#### 3. 适配器示例伪代码（复用 `BridgeServer`）

以下伪代码演示如何用几十行 Python 将任意 OpenAI 兼容流式 API（DeepSeek / 混元 / 本地模型）接入桌宠：

```python
import asyncio
import os
from bridge_server import Action, BridgeServer, Delta, Done

# 环境变量示例：
#   PET_BRIDGE_TOKEN=<高强度随机 Token>
#   LLM_BASE_URL=https://api.deepseek.com/v1    # 或腾讯混元 / 任意 OpenAI 兼容端点
#   LLM_API_KEY=<你的 API Key>
#   LLM_MODEL=deepseek-chat

async def custom_ai_reply(text: str, session_id: str):
    """按桥接协议产出 Delta 片段，最后产出一个 Done 帧。"""
    # 1. 调用你自己的 AI 流式接口（伪代码，可替换为 openai.AsyncOpenAI 等 SDK）
    full_reply = ""
    async for chunk in call_openai_compatible_stream(
        base_url=os.environ["LLM_BASE_URL"],
        api_key=os.environ["LLM_API_KEY"],
        model=os.environ["LLM_MODEL"],
        session_id=session_id,
        user_text=text,
        system_prompt="简短自然地回复；如需表达情绪，在结尾输出标签 [happy|calm|sad|excited|sleepy]。",
    ):
        # 2. 每收到一段文本，立即向桌面端推送 delta 帧
        if chunk:
            full_reply += chunk
            yield Delta(chunk)

    # 3. 从回复中解析情绪与可选动作（非法值会被 build_done 自动降级，不会中断会话）
    emotion = parse_emotion(full_reply, default="calm")  # happy / sleepy / calm / excited / sad
    action = parse_open_app_action(full_reply)           # None 或 Action(type="open_app", name="notepad")

    # 4. 发送 done 结束帧
    yield Done(emotion=emotion, action=action)

async def main():
    server = BridgeServer(
        host="0.0.0.0",
        port=18765,
        generate_reply=custom_ai_reply,
        auth_token=os.environ["PET_BRIDGE_TOKEN"],
        require_auth=True,
    )
    async with server:
        await asyncio.Future()

if __name__ == "__main__":
    asyncio.run(main())
```

启动适配器后，在桌宠本地 `config.json` 中设置 `"mode": "cloud"`、`bridge.enabled: true`、`bridge.url: "wss://你的地址"` 并注入同一个 `PET_BRIDGE_TOKEN` 即可联调。

---

## 环境要求与安装

### 环境要求

- **操作系统**：Windows 10 / 11（x64）
- **Python**：3.10 及以上（开发与测试基于 Python 3.13）
- **Node.js**：18+（用于运行或打包 Electron 壳）
- **本地 TTS（可选）**：用户自行准备的 GPT-SoVITS（建议 NVIDIA 显卡，显存 4 GB 以上）；未配置时可静音或仅用提示音运行。

### 1. 安装 Python 依赖

```powershell
pip install "numpy>=1.24" "websockets>=12.0" sounddevice
```

### 2. 安装 Electron 桌宠壳依赖

```powershell
cd shell
npm install
```

### 3. 启动本地语音服务与桌宠壳

**终端 1：启动本地语音服务**

```powershell
Copy-Item config.example.json config.json
# 编辑 config.json，填写 ASR Key / 白名单应用路径等（见下文“配置说明”）
python voice_service.py --config config.json
```

> 若暂未接麦克风或 ASR，仅想预览桌面壳交互，可运行纯本地演示广播：
> `python shell_ws.py`

**终端 2：启动 Electron 透明桌宠窗口**

```powershell
cd shell
npm start
```

### 4. 可选：启动外部 GPT-SoVITS Sidecar

本仓库**不包含** GPT-SoVITS 代码、模型或音色权重。如需本地语音合成，请按 GPT-SoVITS 官方指引在本机启动 `api_v2.py`，并仅监听回环地址：

```powershell
# 在你的 GPT-SoVITS 目录中执行
.\runtime\python.exe api_v2.py -a 127.0.0.1 -p 9880 -c GPT_SoVITS/configs/tts_infer.yaml
```

### 5. 可选：部署云端桥（自定义 AI 或 AstrBot）

如只需纯本地模式（默认 `"mode": "local"`），可**跳过本步**。如需启用 `"mode": "cloud"`，可二选一：

- **接入你自己的 AI（推荐，不依赖 AstrBot / 小鱼儿）**：参照上方 [自定义云端 AI 桥接协议与适配器示例](#自定义云端-ai-桥接协议与适配器示例)，直接复用 [bridge_server.py](./bridge_server.py) 或用任意语言实现该 WebSocket 协议，对接 DeepSeek 官方 API、腾讯混元（Hunyuan）或任何 OpenAI 兼容接口。
- **使用 AstrBot 参考实现**：如果你恰好使用 AstrBot，可将根目录下的 `bridge_server.py`、`astrbot_reply.py`、`pet_bridge.py` 集成至 AstrBot 插件中，完整步骤与安全配置见 [DEPLOY.md](./DEPLOY.md) 与 [INTEGRATE.md](./INTEGRATE.md)。

### 6. 可选：构建 Windows NSIS 安装包

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\build-installer.ps1
```

详细打包机制与安全排除规则见 [PACKAGING.md](./PACKAGING.md)。

---

## 配置说明

将 [config.example.json](./config.example.json) 复制为 `config.json` 后按需修改。**所有敏感凭据均支持通过环境变量注入**（留空或保持占位符即可，推荐做法）：

| 配置段 | 关键字段 | 说明 |
| :--- | :--- | :--- |
| 顶层 | `mode` | `"local"`（纯本地，默认，无需云端）或 `"cloud"`（连接实现了桥接协议的任意云端 AI 适配器） |
| `bridge` | `enabled` / `url` / `token` / `token_env` | 可选云端桥地址（公网推荐 `wss://` 或内网组网）与高强度 Token（环境变量 `PET_BRIDGE_TOKEN`） |
| `asr` | `provider` | `"openai_compatible"`（默认硅基流动 `FunAudioLLM/SenseVoiceSmall`，环境变量 `ASR_API_KEY`）、`"dashscope"`（环境变量 `DASHSCOPE_API_KEY`）或 `"mock"` |
| `tts` | `base_url` / `ref_audio_path` / `prompt_text` | 本地 GPT-SoVITS HTTP 地址（默认 `http://127.0.0.1:9880`）与你自备的参考音频及文本 |
| `vad` / `barge_in` | `short_end_silence_ms` / `threshold_boost` | 短指令静音端点与外放防回声打断门限系数 |
| `fast_path` | `enabled` / `cue_mode` | 本地快路径开关与提示音策略（`beep` / `tts_parallel` / `tts` / `none`） |
| `whitelist` | `apps` / `aliases` / `cooldown_sec` | 允许启动/管理的本地 `.exe` 应用映射、别名与冷却秒数 |
| `skills` | `enabled` / `confirm_timeout_sec` | 技能开关、桌面确认超时（默认 15 秒）与本地免确认策略 |
| `shell` | `host` / `port` / `web_enabled` / `web_port` | 本地壳 WebSocket 地址（默认 `127.0.0.1:18766`）与可选平板静态页端口（`18767`） |

> 切勿将包含真实 Token / API Key 的 `config.json` 提交到 Git 或分享给他人。

---

## 透明 WebM 动作包制作与安装指南

本仓库**不包含**任何第三方非商用 `.webm` 动作视频或受版权保护的鲸鱼娘静态 PNG 立绘。你可以按以下规范制作或安装自己的透明背景动作包。

> **第三方动作素材使用边界提醒**：
> 如果你选择在本地自行使用 **DeepSeek Harness / [luweiyabo/dsh-whale-pet](https://github.com/luweiyabo/dsh-whale-pet)** 作者的动作素材，请务必遵守原作者协议：**仅供个人自用、严禁任何商业用途、禁止二次打包或再分发，并请尊重与署名原作者（Credit Author）**。

### 1. 制作透明 WebM（VP9 + Alpha）

桌宠壳使用 Chromium / Electron 原生 `<video>` 解码透明通道视频。可将带 Alpha 透明通道的 PNG 序列帧（例如 `frame_0001.png`、`frame_0002.png` ...）通过 `ffmpeg` 编码为 VP9 + Alpha 格式的 `.webm`：

```bash
ffmpeg -framerate 24 -i frame_%04d.png \
  -c:v libvpx-vp9 -pix_fmt yuva420p -auto-alt-ref 0 \
  -b:v 800k -an clips/idle_calm_01.webm
```

编码要点：
- **必须**指定 `-c:v libvpx-vp9`、`-pix_fmt yuva420p` 与 `-auto-alt-ref 0`，否则 VP9 不会保留透明背景（Alpha 通道）。
- 建议加上 `-an` 移除音轨（语音由本地 `voice_service.py` 统一播放）。
- 建议分辨率 `512x512` 或 `720x720`，单片段时长 `2~5` 秒，保证流畅切换与低内存占用。

### 2. 动作包目录结构

```text
<motions_root>/
  <pack_id>/                  # 默认 pack_id 为 sample；仅允许字母、数字、-、_
    manifest.json             # 动作包清单（必填）
    clips/                    # 透明背景 WebM 视频片段目录
      idle_calm_01.webm
      listening_focus_01.webm
      thinking_tilt_01.webm
      speaking_calm_01.webm
      emotion_happy_01.webm
      interact_drag_01.webm
      ...
```

### 3. `manifest.json` 字段与示例

**顶层字段**：

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `schema_version` | number | 清单协议版本，当前固定为 `1` |
| `pack_id` | string | 动作包唯一标识（如 `sample`、`my_pet_v1`），仅限 `[A-Za-z0-9_-]` |
| `name` | string | 动作包显示名称 |
| `version` | string | 动作包版本号 |
| `default_crossfade_ms` | number | 默认片段交叉淡入淡出时长（毫秒，默认 `220`） |
| `default_cooldown_ms` | number | 默认片段冷却时长（毫秒，默认 `4000`） |
| `idle_rotate_ms` | number | 可选，待机轮播切换间隔（毫秒，如 `7500`） |
| `clips` | array | 动作片段定义数组 |

**单个 `clip` 条目字段**：

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `id` | string | 片段唯一 ID |
| `file` | string | 相对当前动作包目录的安全 `.webm` 路径（如 `clips/idle_calm_01.webm`，禁止 `..`、反斜杠与远程 URL） |
| `category` | string | 分类名（通常与 `state` 一致） |
| `state` | string | 对应状态（见下方支持的状态列表） |
| `emotions` | string[] | 适配情绪标签数组 |
| `triggers` | string[] | 可选交互触发器：`click`（点击）、`drag`（拖拽） |
| `loop` | boolean | 是否循环播放；`false` 时播完后自动回归当前语音状态或 `idle` |
| `weight` | number | 加权随机抽中权重（`> 0`，默认 `1`） |
| `duration_ms` | number | 预期时长（毫秒），非循环片段用于兜底超时回归 |
| `cooldown_ms` | number | 冷却时间（毫秒），避免同一片段短时间内反复抽中 |

**精简 `manifest.json` 示例**（完整模板见 [shell/web/motions/sample/manifest.json](./shell/web/motions/sample/manifest.json)）：

```json
{
  "schema_version": 1,
  "pack_id": "sample",
  "name": "我的自定义动作包",
  "version": "1.0.0",
  "default_crossfade_ms": 220,
  "default_cooldown_ms": 4000,
  "idle_rotate_ms": 7500,
  "clips": [
    {
      "id": "idle_calm_01",
      "file": "clips/idle_calm_01.webm",
      "category": "idle",
      "state": "idle",
      "emotions": ["calm"],
      "loop": true,
      "weight": 6,
      "duration_ms": 4000,
      "cooldown_ms": 8000
    },
    {
      "id": "listening_focus_01",
      "file": "clips/listening_focus_01.webm",
      "category": "listening",
      "state": "listening",
      "emotions": ["calm", "happy", "excited", "sad", "sleepy", "shy"],
      "loop": true,
      "weight": 10,
      "duration_ms": 2600,
      "cooldown_ms": 0
    },
    {
      "id": "emotion_happy_01",
      "file": "clips/emotion_happy_01.webm",
      "category": "happy",
      "state": "happy",
      "emotions": ["happy"],
      "triggers": ["click"],
      "loop": false,
      "weight": 10,
      "duration_ms": 2800,
      "cooldown_ms": 5000
    }
  ]
}
```

### 4. 支持的状态、情绪与触发器

- **状态（`state`）**：`idle`、`listening`、`thinking`、`speaking`、`happy`、`sad`、`sleepy`、`excited`、`calm`、`shy`
- **情绪标签（`emotions`）**：`calm`、`happy`、`excited`、`sleepy`、`sad`、`shy`
- **交互触发器（`triggers`）**：`click`、`drag`

### 5. 安装路径（源码运行 & 打包安装版）

Electron 桌面壳加载动作包时，**优先读取用户数据目录，若缺失则回退至应用内默认目录**：

- **打包安装版（及源码运行时的用户数据优先路径）**：
  `%APPDATA%\XiaoYuErPet\motions\<pack_id>\`
  （默认动作包路径为 `%APPDATA%\XiaoYuErPet\motions\sample\clips\*.webm`；也可通过环境变量 `XIAOYUER_DATA_DIR` 自定义用户数据根目录；升级安装包时绝不会覆盖你放入的动作包。）
- **源码运行目录（开发期回退路径 & 平板静态页服务路径）**：
  `shell\web\motions\<pack_id>\`（默认 `shell\web\motions\sample\clips\*.webm`）
- **切换自定义动作包**：在窗口或平板浏览器 URL 后附加查询参数 `?motion_pack=<pack_id>`（例如 `?motion_pack=my_pet_v1`）。

### 6. 自动回退机制（Fallback）

当 `manifest.json` 不存在、片段列表为空、对应的 `.webm` 文件缺失或解码失败时，`motion-loader.js` 与 `pet-avatar.js` 会**静默、无报错地自动回退**至 `shell/web/assets/` 下的静态透明 PNG 情绪立绘（`calm.png` / `happy.png` / `sad.png`），保留呼吸动画、离线徽章与像素级鼠标穿透能力。

> 由于公开仓库已排除第三方鲸鱼娘 PNG 图片，若需使用静态 PNG 回退，请将你原创或合法授权的透明 PNG 放入 `shell/web/assets/`（命名与尺寸规范见 [shell/web/assets/README.md](./shell/web/assets/README.md)）。

---

## 本地语音合成（GPT-SoVITS）配置指南

> **语音版权与权重声明**：
> 因涉及游戏角色语音版权与声优权益，本项目**不开源、不提供、不分发任何音色模型权重（`.ckpt` / `.pth`）或参考音频（`.wav`）**。本仓库仅提供对接外部 GPT-SoVITS 的方法与配置模板，请使用**你自己录制、已获本人明确授权，或具有合法开源授权的音色**。

### 1. 安装外部 GPT-SoVITS

前往上游开源仓库 [RVC-Boss/GPT-SoVITS](https://github.com/RVC-Boss/GPT-SoVITS)（MIT License），按官方指引在本地独立目录完成安装（Windows 推荐使用官方整合包或独立虚拟环境）。本仓库不捆绑 GPT-SoVITS 代码或底模。

### 2. 训练或准备你自己的合规音色

1. 准备合规授权的干净人声素材，按 GPT-SoVITS 官方 WebUI 流程完成微调训练，得到你自己的 GPT 权重（`.ckpt`）与 SoVITS 权重（`.pth`）；或使用 GPT-SoVITS 自带/合法开源底模进行零样本参考推理。
2. 准备一条 **3~10 秒**、无明显背景噪音与混响的参考音频（推荐 `.wav` 格式），以及该音频**一字不差对应的参考文本（`prompt_text`）**。

### 3. 启动 GPT-SoVITS `api_v2` 服务

在你的 GPT-SoVITS 目录中启动 HTTP API v2，建议仅绑定本机回环地址 `127.0.0.1:9880`，避免向局域网或公网暴露：

```powershell
.\runtime\python.exe api_v2.py -a 127.0.0.1 -p 9880 -c GPT_SoVITS/configs/tts_infer.yaml
```

> 若希望 `api_v2.py` 启动时直接加载你的权重，可在 `GPT_SoVITS/configs/tts_infer.yaml` 中预设模型路径；或通过下方 `config.json` 的 `load_weights_on_start: true` 由 `voice_service.py` 启动时自动调用切模接口加载。

### 4. 配置 `config.json` 中的 `tts` 字段

在复制生成的本地 `config.json`（已由 `.gitignore` 排除，切勿提交）中配置 `tts` 段：

```json
"tts": {
  "base_url": "http://127.0.0.1:9880",
  "api_version": "v2",
  "ref_audio_path": "C:\\path\\to\\your_authorized_ref.wav",
  "prompt_text": "这里填写与参考音频完全一致的文字内容。",
  "prompt_lang": "zh",
  "text_lang": "zh",
  "gpt_weights": "C:\\path\\to\\GPT_weights_v2\\your_voice.ckpt",
  "sovits_weights": "C:\\path\\to\\SoVITS_weights_v2\\your_voice.pth",
  "load_weights_on_start": false,
  "timeout": 60,
  "params": {
    "text_split_method": "cut0",
    "batch_size": 1,
    "speed_factor": 1.0,
    "top_k": 15,
    "top_p": 1.0,
    "temperature": 1.0
  }
}
```

| 字段 | 说明 |
| :--- | :--- |
| `base_url` | 外部 GPT-SoVITS HTTP 服务地址，默认 `http://127.0.0.1:9880` |
| `api_version` | 固定为 `"v2"`（对应 `api_v2.py`） |
| `ref_audio_path` | 本机参考音频 `.wav` 的**绝对路径**（自备，切勿提交到仓库） |
| `prompt_text` | 参考音频对应的准确文字转写 |
| `prompt_lang` / `text_lang` | 参考音频语种与待合成目标语种（如 `"zh"`、`"en"`、`"ja"`） |
| `gpt_weights` / `sovits_weights` | 本机自备 `.ckpt` / `.pth` 权重绝对路径（仅 `load_weights_on_start` 为 `true` 时自动切换） |
| `load_weights_on_start` | 是否在 `voice_service.py` 启动时自动调用 `/set_gpt_weights` 与 `/set_sovits_weights` |
| `timeout` | 单句 TTS 请求超时秒数（默认 `60`） |
| `params` | 透传给 GPT-SoVITS 的推理参数（`text_split_method`、`batch_size`、`speed_factor`、`top_k`、`top_p`、`temperature`） |

---

## 技能系统（Skills）

本地技能统一存放在 [skills/](./skills/) 目录，启动时由 `skill_runtime.py` 自动扫描加载；单个技能损坏会自动跳过，不影响主服务运行。

### 内置技能一览

| 技能 ID | 权限等级 | 说明 |
| :--- | :--- | :--- |
| `play_motion` | `expression`（表现） | 触发桌宠播放指定状态或动作片段 |
| `tell_time` | `read_only`（只读） | 语音与气泡播报当前本地时间 |
| `system_info` | `read_only`（只读） | 查询基础电量、CPU 与时间信息 |
| `media_control` | `read_only` / 媒体控制 | 控制本机媒体播放/暂停/切歌/音量 |
| `focus_app` | `read_only` / 窗口切换 | 将已运行的白名单应用窗口切到前台 |
| `minimize_app` | `read_only` / 窗口控制 | 最小化指定白名单应用窗口 |
| `open_app` | `sensitive`（需确认） | 打开白名单中登记的本地 `.exe` 应用 |
| `close_app` | `sensitive`（需确认） | 关闭白名单应用（先发 `WM_CLOSE` 优雅关窗，超时后再终止进程树并复核退出） |

### 权限分层与自定义扩展

- **`expression`（表现层）**：无系统副作用，自动执行。
- **`read_only`（只读层）**：自动执行并记录本地审计日志。
- **`sensitive`（敏感层）**：必须经过 PC 桌面确认弹层（支持点击“允许/拒绝”或口头说“确认/取消”，超时自动拒绝；无桌面壳在线时一律拒绝）。
- **自定义技能**：在 `skills/<your_skill>/` 下放置 `skill.json` 与 `handler.py` 即可扩展。完整协议与开发规范见 [SKILLS-README.md](./SKILLS-README.md) 和 [SKILL-SYSTEM-DESIGN.md](./SKILL-SYSTEM-DESIGN.md)。

---

## 应用白名单（Whitelist）

`whitelist.py` 是所有应用控制类技能的唯一底层守门人，内置严格安全约束：

1. **仅限绝对路径 `.exe`**：拒绝相对路径、`.bat`、`.cmd`、`.ps1`、`.vbs`、`.lnk`、URL 协议等非 `.exe` 目标。
2. **内置高危黑名单（Deny List）**：即使误写入配置，也会自动拦截 `cmd.exe`、`powershell.exe`、`pwsh.exe`、`regedit.exe`、`taskkill.exe`、`explorer.exe`、`control.exe` 等系统管理工具。
3. **禁止 Shell 拼接**：全程 `subprocess.Popen(..., shell=False)`，云端或语音传来的应用名仅做精确白名单/别名查表，绝不拼入命令行。
4. **冷却与确认保护**：同一应用默认 3 秒冷却防抖；云端发起（`source == "cloud"`）的敏感操作**永远强制要求桌面确认**，本地语音则可按需在 `config.json` 中为指定应用配置免确认。

---

## 隐私与安全

- **无密钥入库**：`.gitignore` 与打包脚本双重拦截 `config.json`、`pet_token.txt`、`*.log`、`*.key` 等敏感文件。
- **云端桥强制鉴权**：`bridge_server.py` 使用常量时间比对（`hmac.compare_digest`）校验 Token，`require_auth=True` 且 Token 为空时拒绝启动；鉴权失败直接以 `4401` 断开连接。公网部署请务必配合 `wss://` 反向代理或 Tailscale/WireGuard 组网。
- **最小权限桌面壳**：Electron 启用 `contextIsolation: true`、`sandbox: true`、`nodeIntegration: false`；`shell_ws.py` 默认仅监听 `127.0.0.1:18766`，不向渲染层暴露任意命令执行接口；平板静态服务严格限制在 `shell/web/` 目录内。
- **日志与回传脱敏**：技能输出在回传与展示前自动裁剪长度并脱敏常见密钥模式（`sk-`、`Bearer`、`token`、`password` 等）。
- **版权与素材边界**：本开源仓库**不包含**任何第三方非商用 `.webm` 动作视频、鲸鱼娘静态 PNG 立绘、语音模型权重（`.ckpt`/`.pth`）或游戏角色参考音频（`.wav`）；用户需自行制作或使用合规授权素材放入 `shell/web/motions/sample/clips/`（或打包版的 `%APPDATA%\XiaoYuErPet\motions\sample\clips\`）与 `shell/web/assets/`。

---

## 致谢与归属（Attribution）

本项目原创代码与文档基于 **MIT License** 开源（见 [LICENSE](./LICENSE)）。

项目在设计、交互与生态集成中借鉴或对接了以下开源项目与服务，完整作者、已核实许可证与素材边界说明请查阅 [ATTRIBUTION.md](./ATTRIBUTION.md)：

- **[luweiyabo/dsh-whale-pet](https://github.com/luweiyabo/dsh-whale-pet)**（代码 MIT，媒体非商用）：借鉴透明 WebM 动作包目录与状态切换思路（其非商用媒体素材与鲸鱼娘立绘均已彻底排除）
- **[PHANTOMTONYT/line](https://github.com/PHANTOMTONYT/line)**（MIT）、**[saadkamal/opensky](https://github.com/saadkamal/opensky)**（MIT）：桌面宠物架构与交互灵感参考
- **[Electron](https://github.com/electron/electron)**（MIT）：桌面透明置顶外壳运行时
- **[RVC-Boss/GPT-SoVITS](https://github.com/RVC-Boss/GPT-SoVITS)**（MIT）：可选外部本地 TTS Sidecar（不捆绑源码与权重）
- **[AstrBotDevs/AstrBot](https://github.com/AstrBotDevs/AstrBot)**（AGPL-3.0）：可选云端人格与记忆大脑宿主（仅通过网络桥接集成，绝不捆绑）
- **FunAudioLLM/SenseVoiceSmall & SiliconFlow**：可选云端 ASR 后端
- **DeepSeek**：开发测试期使用的大语言模型选项之一

---

## 已知限制（Limitations）

- **仅面向 Windows 平台**：窗口管理（Win32 `WM_CLOSE` / 进程树清理）、系统托盘与 NSIS 打包脚本均基于 Windows 实现，暂未适配 macOS / Linux。
- **能量 VAD 与外放回声**：当前内置零依赖能量门限 VAD，在嘈杂环境或扬声器大音量外放时，回声仍可能触发误打断（建议佩戴耳机或调高 `barge_in.threshold_boost`）。
- **非分片流式 TTS**：本地 GPT-SoVITS 当前按切句逐句请求完整 WAV 后入队播放，暂未启用音频流分片播放；首句延迟受本机显卡推理速度影响。
- **不自带音色权重、参考音频、动作视频与鲸鱼娘立绘**：为遵守游戏语音与美术版权并控制仓库体积，克隆后默认无 `.webm` 动作视频、无第三方 PNG 立绘、无 TTS 权重/参考音频，需用户按上方指南自行配置合规音色与动作包/静态立绘。
- **无代码签名证书**：通过 `scripts/build-installer.ps1` 构建的本地安装包未进行商业代码签名，Windows SmartScreen 首次运行可能会弹出未知发布者提示。

---

## 文档索引

- [ATTRIBUTION.md](./ATTRIBUTION.md) — 第三方项目归属、许可证核实状态与素材边界说明
- [DEPLOY.md](./DEPLOY.md) — 云端 AstrBot WebSocket 桥部署与低延迟调优指南
- [INTEGRATE.md](./INTEGRATE.md) — `astrbot_plugin_local_node` 三步快速集成指引
- [SKILLS-README.md](./SKILLS-README.md) — 技能系统使用、安全红线与自定义技能开发
- [SKILL-SYSTEM-DESIGN.md](./SKILL-SYSTEM-DESIGN.md) — 技能协议、权限分层与架构设计
- [PACKAGING.md](./PACKAGING.md) — Windows NSIS 安装包构建与用户数据隔离说明
- [MENU-DESIGN.md](./MENU-DESIGN.md) — 右键菜单、悬停子菜单与跨端交互设计
- [shell/web/motions/sample/README.md](./shell/web/motions/sample/README.md) — 透明 WebM 动作包格式与制作命令
- [shell/web/assets/README.md](./shell/web/assets/README.md) — 静态情绪立绘占位说明与自备 PNG 替换指南
