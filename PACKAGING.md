# 小鱼儿桌宠 Windows 打包指南（Packaging Phase 1）

本文档说明小鱼儿桌宠（XiaoYuErPet）Windows 桌面安装包（Phase 1）的架构设计、安全红线、目录布局与构建步骤。

---

## 1. 打包路线总览

| 组件 | Phase 1 方案 | 说明 |
| --- | --- | --- |
| 安装器 | `electron-builder` NSIS（用户级） | `perMachine: false`、`oneClick: false`，允许自定义安装目录，创建桌面与开始菜单快捷方式，自带卸载程序 |
| 桌面壳运行时 | Electron `33.2.1` | 严格锁版本，通过 `electronDist: ./node_modules/electron/dist` 复用本地文件，避免重复下载 ~115 MB |
| 本地语音服务 | 嵌入式 Python（`python-3.13.12-embed-amd64.zip`） | 打包到 `resources/python-embed/`，携带最小依赖（`numpy`、`websockets`、`sounddevice`、`cffi`、`pycparser`），由 Electron 主进程自动拉起与退出清理 |
| GPT-SoVITS（TTS） | **仅外部 Sidecar（绝不打包）** | 仅在设置/首次运行向导中提供状态探测（HTTP 探测 `tts.base_url`）与本地一键启动按钮 |
| 用户数据目录 | `%APPDATA%\XiaoYuErPet` | 存放 `config.json`、`skills/`、`motions/`、`logs/`、`pet-shell-state.json`；首次运行从模板初始化，**升级时绝不覆盖用户文件** |
| 应用生命周期 | 单实例 + 系统托盘 + 开机自启 + 首次运行向导 | `requestSingleInstanceLock()` 防止重复多开；托盘与设置页均提供开机自启开关 |

---

## 2. 硬性安全与版权红线

1. **严禁打包真实密钥**：
   - 仓库根目录的 `config.json`、`pet_token.txt`、`*.log` 绝不会进入 `build/stage/` 或最终安装包。
   - 安装包仅携带 `defaults/config.example.json` 占位模板；首次运行时由 `shell/user-data.js` 复制到 `%APPDATA%\XiaoYuErPet\config.json` 并引导用户填写。
2. **严禁打包借用的非商用 WebM 动作片段**：
   - `build/electron-builder.yml` 与 `scripts/prepare-stage.ps1` 均显式排除 `motions/sample/clips/*.webm`（及所有 `*.webm`）。
   - 安装包仅附带 `motions/sample/manifest.json` 与 `motions/sample/README.md`，无 WebM 时渲染器会自动、静默回退至内置 PNG 情绪立绘。
   - 用户可将自制或授权的 `.webm` 放入 `%APPDATA%\XiaoYuErPet\motions\sample\clips\`，桌宠会优先读取用户数据目录的动作包。
3. **严禁打包 GPT-SoVITS 模型与权重**：
   - `scripts/prepare-stage.ps1` 会拒绝任何 `.wav`、`.ckpt`、`.pth` 进入暂存区。
   - `scripts/build-installer.ps1` 会在构建前后执行双重安全审计，若检测到 `config.json`、`pet_token.txt` 或 `.webm` 立即中止并报错。

---

## 3. 目录与运行时路径

### 3.1 安装目录（应用升级时可覆盖）

```text
<安装目录>\
  XiaoYuErPet.exe
  resources\
    app.asar                     # Electron 主进程、preload、设置向导、shell/web（无 *.webm）
    backend\                     # voice_service.py, shell_ws.py, skill_runtime.py, whitelist.py
    defaults\
      config.example.json        # 占位配置模板
      skills\                    # 默认技能模板
      motions\sample\            # manifest.json + README.md（无 *.webm）
    python-embed\                # 嵌入式 Python 3.13.12 + 最小第三方依赖
```

### 3.2 用户数据目录（升级与卸载默认保留）

```text
%APPDATA%\XiaoYuErPet\
  config.json                    # 用户个人配置（Bridge / ASR / TTS / GPT-SoVITS 路径）
  pet-shell-state.json           # 缩放比例、开机自启偏好、向导完成标记
  skills\                        # 用户技能目录（首次运行从 defaults\skills 种子初始化）
  motions\                       # 用户动作包目录（可自行放入 sample\clips\*.webm）
  logs\
    voice-service.log            # 本地语音服务日志
    gptsovits-sidecar.log        # 外部 GPT-SoVITS 启动日志
```

- 升级策略：采用“仅补充缺失文件、绝不覆盖已有文件”的幂等种子逻辑（`shell/user-data.js` 中的 `copyDirIfMissing`）。
- 卸载策略：NSIS 配置 `deleteAppDataOnUninstall: false`，卸载程序默认保留 `%APPDATA%\XiaoYuErPet\`，避免误删个人配置与自制动作包。

---

## 4. 首次运行向导与 GPT-SoVITS Sidecar

- 首次启动检测到 `bridge.url`、`bridge.token` 或当前 ASR provider 的 `api_key` 仍为占位符时，自动弹出 **首次运行向导**（`shell/setup.html`）。
- 支持配置：
  - **Bridge URL / Token**（支持显示/隐藏密码）
  - **ASR 服务商与 API Key**（`openai_compatible` / `dashscope` / `mock`）
  - **GPT-SoVITS 本地目录**：支持“浏览目录”、实时状态检测（HTTP 探测）与“启动 GPT-SoVITS”按钮（自动识别 `runtime\python.exe + api_v2.py` 或常见启动脚本）
  - **开机自启动开关**、**打开用户数据目录**、**重启本地语音服务**
- 后续随时可通过**系统托盘右键菜单 → 设置与引导…** 或 **桌宠右键菜单 → 设置** 重新打开。

---

## 5. 本地构建步骤

### 前置条件

- Windows 10/11 x64
- Node.js 与 npm（`shell/node_modules/electron/dist` 已有 Electron `33.2.1`）
- Python `3.13.12`（用于拷贝同版本最小依赖；若版本不同会自动回退到 `pip install --target`）
- `electron-builder`（在 `shell/` 中作为 devDependency 安装）

### 依赖下载说明（使用 npmmirror 镜像）

- `python-3.13.12-embed-amd64.zip`：约 **10.43 MB**（缓存在 `build/cache/`，二次构建无需重下）
- `electron`：复用 `shell/node_modules/electron/dist`，**0 MB 额外下载**
- `electron-builder` 与 NSIS 工具链：通过 `npmmirror` 下载，`signAndEditExecutable: false` 跳过 `winCodeSign` 下载

### 执行构建

```powershell
# 1. 仅准备暂存目录并做安全审计（可选单独验证）
powershell -ExecutionPolicy Bypass -File .\scripts\prepare-stage.ps1

# 2. 准备嵌入式 Python 3.13.12 运行时并运行冒烟导入校验（可选单独验证）
powershell -ExecutionPolicy Bypass -File .\scripts\prepare-python-embed.ps1

# 3. 一键构建 NSIS 用户级安装程序（输出至 dist\XiaoYuErPet-Setup-<version>-x64.exe）
powershell -ExecutionPolicy Bypass -File .\scripts\build-installer.ps1
```

> **提示**：测试或本地安装前，请先退出当前正在运行的开发态桌宠进程，避免端口 `18766` 占用或覆盖运行中实例。

---

## 6. 验证与测试

```powershell
python -m unittest discover -s . -p "test_*.py" -v
```

包含原有全部 78 项语音/桥接/技能/壳契约测试，以及 `test_packaging.py` 中针对用户数据种子初始化、升级不覆盖、首次运行向导检测、Sidecar 探测与打包安全配置的专项校验。
