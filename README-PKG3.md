# 小鱼儿桌宠 包3：Electron 透明壳 + 平板全屏通用视图（`README-PKG3`）

验收目标（`DESIGN.md`）：电脑与平板间可自由拖拽，挂在副屏/平板不影响打游戏（透明处鼠标穿透），嘴巴张合跟语音播放音量实时同步，情绪表情随对话切换，语音服务未启动时优雅降级为离线状态并自动重连。

---

## 1. 目录结构

```text
D:\DaMoXin\XiaoYuErPet\
├── shell_ws.py               # 包2 <-> 包3 本地 WebSocket 状态广播服务 & 可选平板只读静态 HTTP 服务
├── voice_service.py          # 包2 本地语音服务（已挂载 shell_ws 实时推送 state / emotion / level）
├── config.example.json       # 新增 shell 配置段（默认监听 127.0.0.1:18766）
├── test_shell.py             # 包3 协议、端到端联动与静态安全契约离线单测
└── shell/                    # 包3 桌宠外壳
    ├── package.json          # 锁定 Electron 33.2.1，零额外运行时 npm 依赖
    ├── main.js               # Electron 主进程：透明无边框置顶、跨屏防缩放拖拽、鼠标穿透切换、代码生成托盘图标
    ├── preload.js            # 安全注入抽象宿主接口 window.petHost（开启 contextIsolation + sandbox）
    └── web/                  # 电脑与平板共用的纯 Web 前端（零 Electron API，零外部图片/CDN 资源）
        ├── index.html        # 响应式通用入口（含包4 挂载锚点 #pet-stage）
        ├── styles.css        # 桌面全透明样式 & 平板全屏响应式陪伴背景样式
        ├── pet-avatar.js     # 代码内离屏 Canvas 生成 5 种情绪 + 离线态 PNG 占位图、音量张嘴包络、像素级身体命中检测
        ├── ws-client.js      # 本地 WebSocket 客户端（仅限本机/内网地址、指数退避重连、离线优雅降级）
        └── app.js            # 宿主自适应交互（桌面窗口穿透/拖拽 vs 平板触摸拖拽/全屏切换）
```

---

## 2. 安装体积估算（Install Size Estimate）

| 组成部分 | 磁盘体积 / 内存估算 | 说明 |
| :--- | :--- | :--- |
| **包3 源码（`shell/` + `shell_ws.py`）** | **约 45 KB** | 纯代码生成彩色几何角色 PNG 与托盘图标，无任何外部图片或字体资源 |
| **`electron@33.2.1` 下载包（Windows x64）** | **约 105 – 115 MB** | 首次执行 `npm install` 时下载的单个 Electron 官方预编译 zip 包 |
| **`shell/node_modules/` 解压后占用** | **约 245 – 270 MB** | 零第三方运行时依赖，体积全部来自 Electron 自带的 Chromium + Node 运行时 |
| **PC 运行时内存占用（RAM）** | **约 110 – 160 MB** | 静默不说话时 `requestAnimationFrame` 自动休眠，CPU / GPU 占用接近 0% |
| **平板浏览器端安装体积** | **0 MB（零安装）** | 直接用平板自带浏览器全屏打开同一套 `shell/web/index.html` |

---

## 3. 本地 WebSocket 协议（Shell <-> Package 2）

默认地址：`ws://127.0.0.1:18766`（UTF-8 JSON 帧，**只读状态广播**，不开放执行命令或开软件接口）。

| 方向 | `type` | 示例载荷 | 说明 |
| :--- | :--- | :--- | :--- |
| `Server -> Shell` | `hello` | `{"type":"hello","protocol":1,"state":"idle","emotion":"calm","level":0.0,"ts":1798197200000}` | 客户端连上后立即推送当前完整快照 |
| `Server -> Shell` | `state` | `{"type":"state","state":"listening"}` | 取值：`idle` / `listening` / `thinking` / `speaking` |
| `Server -> Shell` | `emotion` | `{"type":"emotion","emotion":"happy"}` | 取值：`happy` / `sleepy` / `calm` / `excited` / `sad`（非法值回退 `calm`） |
| `Server -> Shell` | `level` | `{"type":"level","level":0.42}` | TTS 播放实时归一化音量 `0.0 ~ 1.0`（~40ms/帧，句末与打断时必发 `0.0` 闭嘴） |
| `Shell <-> Server` | `ping` / `pong` | `{"type":"ping"}` -> `{"type":"pong","ts":...}` | 保活心跳（15s 周期） |

- **离线优雅降级**：若包2 `voice_service.py` 未启动或中途关闭，桌宠壳自动切换为灰蓝色闭目**离线形象**、嘴巴归零闭合、底部微胶囊提示 `语音离线 · Xs 重试`，并以 `1s -> 2s -> 4s -> 8s` 指数退避自动重连（也可点击状态胶囊立即重连）。

---

## 4. 在电脑（PC）上运行

### 4.1 首次安装 Electron（仅需有网时执行一次）

```powershell
cd D:\DaMoXin\XiaoYuErPet\shell
npm install
```

### 4.2 启动桌宠壳与本地语音服务

**终端 1 —— 启动包2 本地语音服务（自动开启 `127.0.0.1:18766` 壳通信端口）：**

```powershell
cd D:\DaMoXin\XiaoYuErPet
python voice_service.py --config config.json
```

> **无麦克风 / 无云端桥时的纯本地离线演示模式**：
> 若只想在本机单独验收桌宠表情切换与张嘴同步，可运行：
> ```powershell
> cd D:\DaMoXin\XiaoYuErPet
> python shell_ws.py
> ```
> 该命令只绑定 `127.0.0.1:18766`，不连接任何外部服务，循环推送 5 种情绪与模拟说话音量波形。

**终端 2 —— 启动包3 Electron 透明桌宠窗口：**

```powershell
cd D:\DaMoXin\XiaoYuErPet\shell
npm start
```

### 4.3 桌面拖拽、鼠标穿透与打游戏防误触

- **拖拽位置**：鼠标移到小鱼儿**身体实心像素**上按住左键即可任意拖动；身体周围的透明区域默认全部穿透到底层桌面或游戏窗口。
- **贴身微开关 / 快捷键 `Alt+Shift+C`**：切换 `智能鼠标穿透（仅身体可点）` 与 `普通窗口模式`（关闭穿透时会显示柔和虚线边界）。
- **游戏全穿透锁 `Alt+Shift+P`**：激活后**连小鱼儿身体也一并鼠标穿透**（形象变为微半透明提示），全屏/无边框打游戏激战时彻底零误触；再按一次 `Alt+Shift+P`（或在系统托盘图标右键菜单中取消勾选）即可恢复交互。
- **右键菜单 / 系统托盘**：在角色身体上点击右键或右键任务栏托盘水蓝色圆点图标，可切换置顶、穿透模式、一键移回主屏右下角或退出。

---

## 5. 在平板（Tablet）上打开

支持两种用法，共用同一套 `shell/web/index.html`：

### 方式 A：平板作为电脑扩展屏（直接把透明窗口拖过去）

1. 使用 Windows 无线显示器投影、SuperDisplay、Spacedesk 或视频线将平板设为电脑**扩展屏**。
2. 在电脑上启动 `npm start`，按住小鱼儿直接拖到平板屏幕上（主进程拖拽锁定物理逻辑宽高 `340×420`，跨不同 DPI 缩放比例的显示器不会变形）。
3. 按下 `Alt+Shift+P` 开启全穿透锁或保持默认智能穿透，主屏全屏打游戏不受任何焦点干扰。

### 方式 B：平板浏览器全屏直开同一 Web 页面（无需扩展屏软件）

1. 编辑 `D:\DaMoXin\XiaoYuErPet\config.json` 中的 `shell` 段，允许局域网设备连接并开启内置只读静态网页服务（严格锁定在 `shell/web/` 目录，不暴露配置文件与源码）：
   ```json
   "shell": {
     "enabled": true,
     "host": "0.0.0.0",
     "port": 18766,
     "web_enabled": true,
     "web_port": 18767
   }
   ```
2. 启动 `python voice_service.py --config config.json`（或离线演示：`python shell_ws.py --host 0.0.0.0 --serve-web`），并确认 Windows 防火墙仅在**专用网络（家庭局域网）**放行 TCP `18766` 与 `18767`。
3. 查看电脑局域网 IP（如 `192.168.1.10`），在同一 Wi-Fi 下的平板浏览器访问：
   ```text
   http://192.168.1.10:18767/
   ```
   - 页面会自动连接同主机的 `ws://192.168.1.10:18766`（也可点击右上角 `连接地址` 按钮手动填入局域网地址，或通过 `?ws=ws://192.168.1.10:18766` 指定；客户端内置校验仅允许连接本机或局域网私有 IP）。
4. 点击右上角 **`全屏`** 按钮（或使用平板浏览器的“添加到主屏幕”），单指触摸小鱼儿即可在全屏任意位置拖动摆放，横竖屏旋转时自动防越界。

---

## 6. 包4 升级指南：替换为真实 PNG 立绘或 Live2D（Hook Points）

升级包4 时，**包1、包2、`shell/main.js`、`shell/preload.js`、`shell/web/ws-client.js` 均无需修改**。所有形象渲染逻辑收敛在 `shell/web/pet-avatar.js` 的渲染器接口中，并在 `shell/web/app.js` 挂载到 `#pet-stage`：

### 6.1 渲染器统一契约接口

自定义渲染器只需实现以下 6 个方法，并在 `shell/web/app.js` 中替换 `global.PetAvatar.createPlaceholderRenderer()`：

```js
const renderer = {
  mount(stageElement) {},         // 在 #pet-stage 内挂载 <img> 或 Live2D <canvas>
  setEmotion(emotion) {},         // "happy" | "sleepy" | "calm" | "excited" | "sad" -> 返回生效情绪名
  setMouthLevel(level) {},        // 0.0 ~ 1.0 实时音量，驱动嘴巴张合或 ParamMouthOpenY
  setOnline(online) {},           // true 在线 / false 语音服务离线降级态
  hitTest(clientX, clientY) {},   // 返回 boolean：该视口坐标是否落在角色实体身体上（驱动桌面壳透明穿透）
  destroy() {},                   // 释放定时器 / WebGL 资源
};
```

### 6.2 替换为真实 PNG 立绘序列帧

1. 将画师绘制的透明底 PNG 放入 `shell/web/assets/`，例如：
   - `calm_closed.png`、`calm_half.png`、`calm_open.png`（其余 `happy` / `excited` / `sleepy` / `sad` / `offline` 同理）。
2. 在 `shell/web/pet-avatar.js` 中将 `buildGeneratedAssets()` 改为使用 `new Image()` 加载上述本地相对路径图片，并在 `onload` 后绘制到 `280×320` 离屏 `<canvas>` 提取一次 `alphaMask`（`70×80` 透明度掩码）。这样无需手写碰撞框，即可自动获得贴合新立绘边缘的桌面鼠标穿透效果。

### 6.3 升级为 Live2D（`pixi.js` + `pixi-live2d-display`）

1. 将本地打包好的 `pixi.min.js`、`cubism4.min.js`、`pixi-live2d-display.min.js` 与小鱼儿 `.model3.json` 模型文件放入 `shell/web/vendor/` 和 `shell/web/model/`（保持本地相对路径引入，不走外部 CDN；`shell_ws.py` 的 `ShellWebServer` 已预留 `.moc3`、`.wasm`、`.json`、`.png` 静态白名单）。
2. 新建 `shell/web/live2d-avatar.js` 实现上述渲染器接口：
   - **`mount(stageEl)`**：创建 `new PIXI.Application({ view: canvas, backgroundAlpha: 0, resizeTo: stageEl })`，加载 `Live2DModel.from("./model/xiaoyuer.model3.json")`。
   - **`setEmotion(emotion)`**：调用 `model.expression(emotion)` 或触发对应待机动作 `model.motion("TapBody", ...)`。
   - **`setMouthLevel(level)`**：在 `beforeModelUpdate` 钩子中平滑写入嘴巴张合参数：
     ```js
     model.internalModel.coreModel.setParameterValueById("ParamMouthOpenY", smoothedLevel);
     ```
   - **`hitTest(clientX, clientY)`**：将视口坐标转换为 Canvas 局部坐标后，使用 `model.containsPoint(point)`（或读取 WebGL 帧缓冲/模型网格包围盒）返回布尔值，Electron 主进程的鼠标点击穿透即可无缝沿用。
3. 在 `shell/web/app.js` 中将 `PetAvatar.createPlaceholderRenderer()` 切换为 `Live2DAvatar.createRenderer()` 即可完成包4 升级。
