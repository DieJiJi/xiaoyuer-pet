# 小鱼儿桌宠 核心交互与系统回归检查清单（REGRESSION-CHECKLIST）

> 本文档覆盖 **menu / focus / scale / motion / skills / modes** 六大核心域的代码级与日志级回归检查项，供每次修改后核验，确保不出现历史问题回退。

---

## 1. 右键菜单（`menu`）

- [x] **点击外部关闭（窗口内 + 窗口外）**：
  - 窗口内、菜单外点击由 `#motion-menu` 透明全屏遮罩（`pointer-events: auto`）与 `document` 捕获阶段 `pointerdown` 拦截，立即调用 `closeMotionMenu()` 并阻止事件穿透到角色拖拽或 HUD 按钮。
  - 窗口外（桌面或其他应用）点击：打开菜单时通过 `pet:menu-open`（`setMenuOpenState(true)`）临时允许主窗口接收失焦事件，触发 `mainWindow.on("blur")` 后发送 `pet:close-menu` 立即关闭菜单并恢复非激活态。
- [x] **按 `Esc` 关闭**：
  - 菜单打开期间由渲染进程 `keydown("Escape")` 与主进程临时全局快捷键 `globalShortcut.register("Escape")` 双重兜底；菜单关闭时立即调用 `unregisterMenuEscapeShortcut()` 释放 `Escape`，绝不残留影响其他应用。
- [x] **侧边二级子菜单无合并/无覆盖 + 边缘自动翻转（Edge Flip）**：
  - `shell/web/menu-layout.js` 中 `computeSubmenuPosition()` 采用显式正间距 `gap = 4px` 分离主/子面板，配合透明 `submenu-hover-bridge` 与斜向安全三角区（`shouldKeepSubmenuOpen`）防断触。
  - 右侧空间不足时自动翻转至左侧（`data-side="left"`）；主菜单居中导致单侧放不下但总宽足够并排时，自动通过 `adjustedMainLeft` 平移主菜单；偏窄窗口则贴边并钳制子菜单 `maxWidth`，彻底杜绝主子菜单覆盖/粘连。
- [x] **菜单项完整性**：切换动作 ▸、技能 ▸、停止说话（闭嘴）、暂停/恢复语音、运行模式切换、桌宠大小滑块、穿透开关、设置、退出。
- **代码核验点**：`shell/main.js`（`setMenuOpenState` / `blur`）、`shell/preload.js`（`setMenuOpen` / `onCloseMenu`）、`shell/web/menu-layout.js`（`computeSubmenuPosition`）、`shell/web/app.js`（`openMotionMenu` / `closeMotionMenu` / `positionMotionSubmenu`）、`shell/web/styles.css`。
- **自动化测试**：`test_shell.py::TestMenuLayoutBehavior`、`test_shell.py::TestFourConsultationIssues::test_issue1_menu_click_outside_and_esc_close_contracts`、`test_shell.py::TestFourConsultationIssues::test_issue2_submenu_side_layout_no_cover_and_edge_flip`。

---

## 2. 焦点保护与非激活浮窗（`focus`）

- [x] **桌宠主窗默认非激活**：`shell/main.js` 创建 `mainWindow` 时使用 `focusable: false, show: false`，展示始终调用 `showInactive()`，二次唤醒 `second-instance` 仅 `showInactive()` + `moveTop()`。
- [x] **麦克风开关非激活，保留前台焦点**：
  - HUD 按钮（`#btn-mic`、`#status-badge`、`#btn-stop-speech`、`#btn-passthrough`）设置 `tabindex="-1"`，在 `mousedown` / `pointerdown` 调用 `e.preventDefault()`，并在点击后主动 `blur()`。
  - 点击 `#btn-mic` 仅通过本地 WebSocket 发送 `{ type: "mic", paused }`，不触发任何 Electron 窗口激活或聚焦操作。
  - 菜单关闭时立即执行 `ensurePetNonActivating()`（`blur()` + `setFocusable(false)`），确保外部编辑器（如 ZCode）光标与前台焦点不被抢占。
- [x] **敏感技能确认弹窗非激活**：`pet:confirm-active` 仅调用 `setAlwaysOnTop(true)` + `showInactive()` + `moveTop()`，绝不调用 `focus()`。
- **代码核验点**：`shell/main.js`（`createPetWindow` / `ensurePetNonActivating` / `pet:confirm-active`）、`shell/web/index.html`、`shell/web/app.js`（`bindNonActivatingButton`）。
- **日志核验点**：`voice-service.log` 中 `mic capture paused` / `mic capture resumed` 与随后 `type_text` 前台打字 `status=ok` 连续成功，未出现 `no_focused_window`。
- **自动化测试**：`test_shell.py::TestFourConsultationIssues::test_issue3_mic_toggle_non_activating_focus_contracts`、`test_type_text_reliable.py`。

---

## 3. 桌宠缩放与持久化（`scale`）

- [x] **右键菜单滑块防正反馈**：Electron 壳中拖动 `#menu-scale-slider` 时仅预览百分比，松手（`pointerup` / `change`）一次性提交 `host.setScale()`，避免窗口 bounds 变更导致滑块位移引发雪崩。
- [x] **设置窗口滑块解耦**：`setup.html` 独立 `step="0.01"` 平滑滑块（防抖预览 `persist: false` + 松手持久化 `persist: true`），`main.js::setWindowScale()` 仅修改 `mainWindow.setBounds()`，绝不改动 `setupWindow`。
- [x] **持久化与锚点**：以右下角为锚点在屏幕 `workArea` 内钳制，写入 `%APPDATA%/XiaoYuErPet/pet-shell-state.json` 并记录 `scale-save` 日志。
- **代码核验点**：`shell/main.js`（`setWindowScale`）、`shell/web/app.js`（`applyScale` / `commitSliderScale`）、`shell/setup.html`。
- **日志核验点**：`shell-main.log` 可见连续平滑中间值记录（如 `scale=1.04 / 1.30 / 1.51 / 0.89 / 0.64 / 0.93`），无跳变卡死。
- **自动化测试**：`test_six_issues.py::TestIssue2ResizeSliderDecoupled`、`test_six_issues.py::TestThreeUserReportedFixes::test_resize_slider_no_feedback_loop_and_scale_logging`。

---

## 4. 动作状态机（`motion`）

- [x] **五态完整流转（`idle` / `single-complete` / `loop` / `auto` / `off`）**：
  - `idle` / `auto`：离线或在线空闲态均可正常播放 WebM 动作，按 `idleRotateMs` 在 `getAutoRotatePool()` 全部合适动作间随机轮播。
  - `single-complete`（`manual_once`）：手动单次点播期间不被重复 `setVoiceState("idle")` / `setEmotion` / `triggerClick` 提前打断；播完触发 `onClipEnded`（或兜底定时器）完整结束后清除手动态，自动回归 `idle` / `auto`。
  - `loop`（`manual_loop`）：手动循环锁定不启动轮播/回归定时器，不被空闲情绪/点击打断；支持原地 `setManualLoop(false)` 无闪烁切回单次并在本轮播完后回归 `auto`；活跃语音态（`listening` / `thinking` / `speaking`）可按优先级接管。
  - `off`（`motionDisabled = true`）：强制回退静态 PNG 并禁用 CSS 呼吸动画，清零全部定时器，忽略语音/情绪/点击/拖拽/上下线事件；点“恢复自动”或点播具体动作即可退出 `off`。
- **代码核验点**：`shell/web/animation-state-machine.js`（`getMotionMode` / `playClipById` / `onClipEnded` / `setManualLoop` / `setMotionDisabled`）、`shell/web/pet-avatar.js`（`applyMotionDecision`）、`shell/web/app.js`、`shell/main.js`（托盘动作子菜单）。
- **自动化测试**：`test_shell.py::TestMotionLoaderAndStateMachine`、`test_shell.py::TestMenuLayoutBehavior::test_disable_motion_static_png_menu_and_state_machine`、`test_shell.py::TestFourConsultationIssues::test_issue4_motion_state_machine_five_modes_transitions`。

---

## 5. 技能系统与白名单（`skills`）

- [x] **本地快路径与真机话术**：`open_app` / `close_app` / `type_text` / `focus_app` / `minimize_app` / `media_control` / `tell_time` / `system_info` / `play_motion`。
- [x] **权限分层与安全红线**：`open_app` 支持“以后直接打开”持久化（`auto_approve_open_apps`）且重启生效；`close_app` 与 `type_text` 永远强制弹窗确认，不可免确认；危险可执行文件（`cmd.exe` / `powershell.exe` 等）拦截。
- [x] **白名单热重载**：设置页保存后无需重启服务即可生效。
- **日志核验点**：`voice-service.log` 中 `open_app`（`ZCode.exe` `status=ok`）、`type_text`（`status=ok`）均正常；注：从右键菜单直接点无默认参数的 `media_control` 会返回 `status=invalid_args`（因 `media_control` 需要 `action` 参数，建议后续为菜单触发提供默认参数或子动作项）。
- **自动化测试**：`test_skills.py`、`test_local_immediate_skills.py`、`test_type_text_reliable.py`、`test_six_issues.py`。

---

## 6. 运行模式（`modes`）

- [x] **三模式切换与持久化**：`local`（纯本地） / `deepseek`（DeepSeek 直连流式对话） / `cloud`（云端 AstrBot 大脑），托盘、右键菜单、设置页与 HUD 徽标实时双向同步。
- [x] **云端混合模式语音确认与降级**：本地技能执行后触发云端流式语音确认，云端异常时降级朗读本地提示句；API Key 严格脱敏，绝不写入日志。
- **日志核验点**：`voice-service.log` 中 `deepseek chat send model=...` 与 `latency_profile path=cloud_hybrid` 正常记录且零密钥泄露。
- **自动化测试**：`test_six_issues.py::TestIssue1DeepSeekDirect`、`test_six_issues.py::TestIssue6CloudHybridMandatorySpokenConfirmation`、`test_bridge.py`、`test_voice.py`。
