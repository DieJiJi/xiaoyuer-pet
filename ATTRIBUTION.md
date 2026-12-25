# 第三方项目归属与许可证声明（ATTRIBUTION / NOTICE）

本仓库中由 **XiaoYuErPet** 原创编写的代码与文档采用 **MIT License**（见根目录 [LICENSE](./LICENSE)）。

本项目在架构设计、交互模式或外部服务对接上参考、借鉴或集成了以下开源项目与云端/本地服务。下表如实记录了各上游项目的仓库地址、许可证类型与核实状态（主要开源项目已于 **2026-12-25 通过 GitHub API 核实**）。

---

## 1. 借鉴与受启发的开源项目

| 项目 | 作者 / 维护者 | 许可证声明 | 核实状态 | 本项目中的使用与边界说明 |
| :--- | :--- | :--- | :--- | :--- |
| **dsh-whale-pet**<br>[luweiyabo/dsh-whale-pet](https://github.com/luweiyabo/dsh-whale-pet) | `luweiyabo` | 代码：**MIT License**<br>媒体/动作视频：**非商用（Non-Commercial）** | **已核实（Verified）**<br>（2026-12-25 通过 GitHub API 核实） | 借鉴了透明 WebM 动作包目录规范、清单结构与多状态切换思路（`shell/web/motion-loader.js`、`shell/web/animation-state-machine.js`、`shell/web/motions/sample/manifest.json`）。**所有借用的非商用 `.webm` 动作片段与鲸鱼娘静态 PNG 均已通过 `.gitignore`、打包脚本与构建配置彻底排除，不随本仓库或安装包分发。** 用户如个人自用原作者动作素材，须遵守非商用、禁止再分发与署名原作者要求。 |
| **line**<br>[PHANTOMTONYT/line](https://github.com/PHANTOMTONYT/line) | `PHANTOMTONYT` | **MIT License** | **已核实（Verified）**<br>（2026-12-25 通过 GitHub API 核实） | 参考了桌面宠物形态与交互设计思路，未直接打包或分发其成品应用。 |
| **opensky**<br>[saadkamal/opensky](https://github.com/saadkamal/opensky) | `saadkamal` | **MIT License** | **已核实（Verified）**<br>（2026-12-25 通过 GitHub API 核实） | 参考了桌面交互与工程设计思路，未直接打包或分发其源码。 |

> **美术与语音素材版权声明**：
> 1. 仓库 `shell/web/assets/` 下的鲸鱼娘静态情绪 PNG（`calm.png`、`happy.png`、`sad.png`）已通过 `.gitignore` 彻底排除出公开发布仓库，仅保留占位说明 [shell/web/assets/README.md](./shell/web/assets/README.md)。
> 2. 本仓库不分发任何 `.webm` 动作视频、语音模型权重（`.ckpt`/`.pth`）或游戏角色参考音频（`.wav`）。

---

## 2. 运行时框架、外部组件与云端服务

| 项目 / 服务 | 作者 / 提供方 | 许可证 / 协议声明 | 核实状态 | 本项目中的使用与边界说明 |
| :--- | :--- | :--- | :--- | :--- |
| **Electron** (`33.2.1`)<br>[electron/electron](https://github.com/electron/electron) | Electron contributors / GitHub Inc. | **MIT License** | **已核实（Verified）**<br>（已核对本地 `shell/node_modules/electron/LICENSE`） | 桌面端透明无边框置顶窗口壳运行时（`shell/`）。本开源仓库不提交 `node_modules/` 与 `electron.zip`。 |
| **GPT-SoVITS**<br>[RVC-Boss/GPT-SoVITS](https://github.com/RVC-Boss/GPT-SoVITS) | `RVC-Boss` / GPT-SoVITS Contributors | **MIT License**（注：具体音色权重另受各自版权与授权协议约束） | **已核实（Verified）**<br>（2026-12-25 通过 GitHub API 核实） | 仅作为外部独立 Sidecar HTTP TTS 服务调用（默认 `http://127.0.0.1:9880`）。本仓库与安装包**均不捆绑** GPT-SoVITS 代码、预训练底模或任何音色权重/参考音频。 |
| **AstrBot**<br>[AstrBotDevs/AstrBot](https://github.com/AstrBotDevs/AstrBot) | `AstrBotDevs` / Soulter & Contributors | **AGPL-3.0** | **已核实（Verified）**<br>（2026-12-25 通过 GitHub API 核实） | **仅通过网络接口集成，绝不捆绑或包含其源码（integration only, not bundled）**。本仓库提供的 `bridge_server.py`、`astrbot_reply.py`、`pet_bridge.py` 为独立 MIT 许可的对接桥模块，由用户按需部署至自建的 AstrBot 插件中；本地默认 `local` 模式可完全不依赖 AstrBot 独立运行。 |
| **SenseVoice** (`FunAudioLLM/SenseVoiceSmall`) / **SiliconFlow**（硅基流动） | FunAudioLLM / SiliconFlow | SenseVoice 模型常见为 Apache-2.0；SiliconFlow 遵循其 API 服务条款 | **仅 API 名称引用**<br>（不分发源码或权重） | 默认可插拔云端语音识别（ASR）后端之一（OpenAI 兼容接口）。用户需自行申请 API Key；本仓库不分发任何模型权重。 |
| **DeepSeek** | DeepSeek（深度求索） | 视具体模型版本与 API 服务条款而定 | **仅服务选项提及**<br>（不分发源码或权重） | 开发联调期使用的云端大语言模型选项之一。本项目云端对话能力支持通过 WebSocket 桥接协议直接对接用户自选的任意 LLM Provider（或可选经由 AstrBot 接入），不内置或分发任何模型。 |

---

## 3. 其他直接依赖与可选接口

- **Python 运行时依赖**（用户本地通过 `pip` 安装，不直接提交源码至本仓库）：
  - `numpy`（BSD-3-Clause）
  - `websockets`（BSD-3-Clause）
  - `sounddevice`（MIT）
- **桌面打包工具**（开发依赖）：
  - `electron-builder`（MIT）
- **可选流式 ASR 适配器**：
  - 阿里云百炼 DashScope `paraformer-realtime-v2`（遵循相应云服务条款，用户需自行配置 `DASHSCOPE_API_KEY`）。
