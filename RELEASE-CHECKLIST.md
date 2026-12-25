# 开源发布检查清单（Release Checklist）

> **重要提醒**：当前已完成发布前文档更新、版权素材排除与最终安全审计，**尚未执行 `git init` 或 `git push`**。确认无误后可由维护者自行初始化仓库并推送。

---

## 1. 发布前阻塞项状态（All Blockers Resolved）

### 原高优先级阻塞项（已全部处理完成）

- [x] **排除 `shell/web/assets/*.png` 鲸鱼娘图片并替换为占位说明**
  - 已在 `.gitignore` 中排除 `shell/web/assets/*.png`（`calm.png`、`happy.png`、`sad.png` 均不进入公开仓库）。
  - 已新增占位说明文件 [shell/web/assets/README.md](./shell/web/assets/README.md)，指引用户放置原创或合法授权的透明背景 PNG 回退立绘。
- [x] **核实核心开源项目许可证并更新 [ATTRIBUTION.md](./ATTRIBUTION.md)**
  - 已于 **2026-12-25 通过 GitHub API 核实**并补齐仓库 URL、移除 `Uncertain` 标记：
    - `luweiyabo/dsh-whale-pet`：MIT（媒体/动作视频为非商用）
    - `PHANTOMTONYT/line`：MIT
    - `saadkamal/opensky`：MIT
    - `RVC-Boss/GPT-SoVITS`：MIT
    - `AstrBotDevs/AstrBot`：AGPL-3.0（仅通过网络接口集成，绝不捆绑源码）
  - `Electron 33.2.1`：MIT（已核对本地 `shell/node_modules/electron/LICENSE`）。
- [x] **排除 `DESIGN.md` 出公开发布**
  - 已将内部早期开发笔记 `DESIGN.md` 加入 `.gitignore`，不再随公开仓库发布。
- [x] **在 [README.md](./README.md) 补全动作包制作/安装指南与语音合规配置说明**
  - 已补充透明 WebM（VP9 + Alpha）`ffmpeg` 编码命令、目录结构、`manifest.json` 字段与示例、支持状态、源码与打包安装路径、自动回退机制，以及 `dsh-whale-pet` 作者动作素材仅限个人非商用、禁止再分发与署名原作者的声明。
  - 已明确声明因游戏角色语音版权原因**不开源权重与参考音频**，仅记录外部 GPT-SoVITS 安装、自备合规授权音色、`api_v2` 启动与 `config.json` 的 `tts` 字段配置方法。

### 可选后续优化项（非阻塞）

- [ ] **统一清理次要文档/占位符中的本机示例目录名 `D:\DaMoXin`**（存在于 `README-PKG2.md`、`README-PKG3.md`、`shell/setup.html` placeholder、`whitelist.py` 注释及单测夹具路径中，不含敏感密钥或个人姓名）。
- [ ] **如需进一步去角色化，可将 `config.example.json` 与 `README-PKG2.md` 中的 `Phoebe` 占位路径名改为通用 `<YOUR_VOICE>`**（当前不含任何真实音频或权重文件）。

---

## 2. 最终自动安全与合规审计结果（2026-12-25）

- [x] **密钥与个人配置已排除**：`config.json`、`pet_token.txt`、`.env*`、`*.pem`、`*.key` 已加入 `.gitignore`。
- [x] **正则安全扫描通过（0 处真实泄露）**：对全部 `69` 个拟发布文件执行 `sk-` API Key、`Bearer` Token、私钥块、公网 IP 正则扫描，结果仅 4 处良性误报：
  - `test_skills.py:390, 429`：脱敏单测夹具假字符串（`sk-1234567890abcdef` / `Bearer secretTokenXYZ123`）；
  - `shell/web/ws-client.js:48`：注释中的 RFC 6598 CGNAT 网段 `100.64.0.0/10`。
- [x] **非商用动作视频与鲸鱼娘图片已排除**：`shell/web/motions/sample/clips/*.webm`（14 个文件）与 `shell/web/assets/*.png`（3 个文件）均已由 `.gitignore` 彻底排除，仅保留模板 `manifest.json`、`README.md` 与 `shell/web/assets/README.md` 占位说明。
- [x] **语音模型权重与测试音频已排除**：`voice_assets/`、`phoebe-test.wav`、`phoebe-test2.wav`、`*.ckpt`、`*.pth`、`*.wav` 等已全部排除。
- [x] **构建产物、依赖、缓存与内部笔记已排除**：`dist/`、`build/cache/`、`build/stage/`、`shell/node_modules/`、`shell/electron.zip`、`__pycache__/`、`*.log`、`*.err`、`DESIGN.md`、`Screenshot_*.jpg`、临时脚本及非发布目录已全部排除。
- [x] **自动化单元测试全部通过**：`python -m unittest discover -s . -p "test_*.py"` 全部通过。

---

## 3. 最终拟发布文件清单与体积统计

- **拟发布文件总数**：`69` 个（含本 `RELEASE-CHECKLIST.md`）
- **拟发布总体积**：约 **`1.08 MB`**（~1,131 KB）
- **已排除文件总量**：`10,483` 个文件，合计约 **`1,617.72 MB`**

| 分类 | 文件路径 | 大小 (Bytes) | 备注 |
| :--- | :--- | ---: | :--- |
| 开源基础文件 | `.gitignore` | 1,055 | 严格排除规则（含 `assets/*.png` 与 `DESIGN.md`） |
| 开源基础文件 | `LICENSE` | 1,081 | MIT License |
| 开源基础文件 | `ATTRIBUTION.md` | 5,289 | 第三方归属与 2026-12-25 GitHub API 已核实许可证 |
| 开源基础文件 | `README.md` | 26,312 | 中文主说明（含动作包制作指南与 GPT-SoVITS 合规配置方法） |
| 开源基础文件 | `RELEASE-CHECKLIST.md` | ~6,500 | 本发布检查清单 |
| 配置模板 | `config.example.json` | 3,294 | 仅含占位符 |
| 云端桥模块 | `astrbot_reply.py` | 25,251 | AstrBot 流式回复桥接 |
| 云端桥模块 | `bridge_server.py` | 17,445 | WebSocket 桥服务（含鉴权） |
| 云端桥模块 | `pet_bridge.py` | 4,347 | 插件生命周期封装 |
| 本地核心服务 | `voice_service.py` | 133,141 | VAD/ASR/TTS/快路径主服务 |
| 本地核心服务 | `local_router.py` | 46,015 | 本地快路径意图路由 |
| 本地核心服务 | `skill_runtime.py` | 44,701 | 技能加载与权限门控 |
| 本地核心服务 | `whitelist.py` | 31,775 | 应用白名单与黑名单守门 |
| 本地核心服务 | `shell_ws.py` | 28,124 | 本地壳 WS 广播与静态服务 |
| 内置技能 (`skills/`) | `skills/close_app/{handler.py,skill.json}` | 5,260 | 敏感：关闭白名单应用 |
| 内置技能 (`skills/`) | `skills/focus_app/{handler.py,skill.json}` | 2,916 | 窗口置前 |
| 内置技能 (`skills/`) | `skills/media_control/{handler.py,skill.json}` | 4,119 | 媒体播放控制 |
| 内置技能 (`skills/`) | `skills/minimize_app/{handler.py,skill.json}` | 2,936 | 窗口最小化 |
| 内置技能 (`skills/`) | `skills/open_app/{handler.py,skill.json}` | 3,104 | 敏感：打开白名单应用 |
| 内置技能 (`skills/`) | `skills/play_motion/{handler.py,skill.json}` | 2,733 | 表现：触发桌宠动作 |
| 内置技能 (`skills/`) | `skills/system_info/{handler.py,skill.json}` | 4,566 | 只读：系统状态查询 |
| 内置技能 (`skills/`) | `skills/tell_time/{handler.py,skill.json}` | 1,398 | 只读：语音报时 |
| 桌面壳 (`shell/`) | `shell/main.js` | 31,872 | Electron 主进程 |
| 桌面壳 (`shell/`) | `shell/preload.js` | 3,402 | 沙箱预加载脚本 |
| 桌面壳 (`shell/`) | `shell/runtime-manager.js` | 11,467 | 嵌入式 Python 与 Sidecar 管理 |
| 桌面壳 (`shell/`) | `shell/setup.html` | 31,620 | 首次运行配置向导界面 |
| 桌面壳 (`shell/`) | `shell/setup-preload.js` | 1,237 | 配置向导预加载 |
| 桌面壳 (`shell/`) | `shell/shortcut-scanner.js` | 23,018 | 本机快捷方式扫描器 |
| 桌面壳 (`shell/`) | `shell/user-data.js` | 19,338 | `%APPDATA%` 幂等种子初始化 |
| 桌面壳 (`shell/`) | `shell/package.json` | 523 | 锁定 Electron 33.2.1 |
| 桌面壳 (`shell/`) | `shell/package-lock.json` | 144,835 | 锁定依赖树 |
| 桌面壳前端 (`shell/web/`) | `shell/web/app.js` | 57,061 | 前端主交互与右键菜单 |
| 桌面壳前端 (`shell/web/`) | `shell/web/animation-state-machine.js` | 19,899 | 多状态动画状态机 |
| 桌面壳前端 (`shell/web/`) | `shell/web/pet-avatar.js` | 17,540 | 形象渲染与像素命中检测 |
| 桌面壳前端 (`shell/web/`) | `shell/web/styles.css` | 14,264 | 桌面透明与平板全屏样式 |
| 桌面壳前端 (`shell/web/`) | `shell/web/ws-client.js` | 12,652 | 本地 WS 客户端与重连 |
| 桌面壳前端 (`shell/web/`) | `shell/web/motion-loader.js` | 9,418 | WebM 动作包加载器 |
| 桌面壳前端 (`shell/web/`) | `shell/web/menu-layout.js` | 9,234 | 边缘翻转菜单布局 |
| 桌面壳前端 (`shell/web/`) | `shell/web/index.html` | 5,899 | 通用 Web 入口 |
| 桌面壳前端 (`shell/web/`) | `shell/web/assets/README.md` | 1,251 | 静态情绪立绘占位说明（已排除 `*.png`） |
| 桌面壳前端 (`shell/web/`) | `shell/web/motions/sample/{manifest.json,README.md}` | 9,254 | 动作包模板清单（已排除 `*.webm`） |
| 构建与打包 | `build/electron-builder.yml` | 1,793 | NSIS 打包与排除配置 |
| 构建与打包 | `scripts/build-installer.ps1` | 3,236 | 一键打包与双重安全审计 |
| 构建与打包 | `scripts/prepare-python-embed.ps1` | 5,511 | 嵌入式 Python 准备脚本 |
| 构建与打包 | `scripts/prepare-stage.ps1` | 4,423 | 暂存区准备与安全拦截 |
| 项目文档 | `DEPLOY.md` | 12,261 | 云端桥部署指南 |
| 项目文档 | `INTEGRATE.md` | 2,675 | 插件三步集成指南 |
| 项目文档 | `CLOUD-EMOTION-PROMPT-NOTE.md` | 8,169 | 云端情绪提示词排查说明 |
| 项目文档 | `SKILLS-README.md` | 9,338 | 技能系统使用指南 |
| 项目文档 | `SKILL-SYSTEM-DESIGN.md` | 13,961 | 技能协议与打包架构设计 |
| 项目文档 | `PACKAGING.md` | 6,784 | Windows 打包说明 |
| 项目文档 | `MENU-DESIGN.md` | 7,110 | 右键菜单交互设计 |
| 项目文档 | `README-PKG2.md` | 7,186 | 包2 语音链路说明 |
| 项目文档 | `README-PKG3.md` | 11,120 | 包3 桌面壳说明 |
| 自动化测试 | `test_bridge.py` | 10,939 | 云端桥单测 |
| 自动化测试 | `test_packaging.py` | 16,474 | 打包与安全契约单测 |
| 自动化测试 | `test_pet_bridge.py` | 6,902 | 插件桥接单测 |
| 自动化测试 | `test_shell.py` | 47,255 | 桌面壳与前端契约单测 |
| 自动化测试 | `test_skills.py` | 57,253 | 技能与权限门控单测 |
| 自动化测试 | `test_voice.py` | 70,099 | 语音链路与白名单单测 |

---

## 4. 首次推送前的推荐核验命令（由维护者手动执行）

```powershell
# 1. 初始化本地仓库并暂存
git init
git add .

# 2. 严格复核暂存文件列表（确认无 config.json / DESIGN.md / assets/*.png / *.webm / *.ckpt / *.pth / *.log / node_modules）
git status --short

# 3. 确认暂存区零真实敏感模式
git grep -E "sk-[A-Za-z0-9]{10,}|Bearer [A-Za-z0-9_\-\.]{16,}" ; if ($LASTEXITCODE -ne 0) { Write-Output "OK: no secret patterns" }

# 4. 运行全部离线测试
python -m unittest discover -s . -p "test_*.py" -v
```
