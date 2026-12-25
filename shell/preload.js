"use strict";

const { contextBridge, ipcRenderer } = require("electron");

/**
 * 向共享 Web 层注入抽象宿主接口 window.petHost。
 * 共享前端（shell/web/*）只检测 window.petHost 是否存在，不直接依赖任何 Electron API。
 */
contextBridge.exposeInMainWorld("petHost", {
  kind: "electron",

  /** 通知主进程指针是否位于桌宠身体或贴身控件上（用于动态鼠标穿透） */
  setOverBody(overBody) {
    ipcRenderer.send("pet:over-body", Boolean(overBody));
  },

  /** 通知主进程右键自定义菜单开启/关闭（用于外部点击 blur 与 Esc 关闭，关闭后立即恢复非激活态） */
  setMenuOpen(open) {
    ipcRenderer.send("pet:menu-open", Boolean(open));
  },

  /** 监听主进程发来的关闭右键菜单指令（点击窗口外 blur 或按下全局 Escape） */
  onCloseMenu(callback) {
    if (typeof callback !== "function") {
      return () => {};
    }
    const listener = (_event, reason) => callback(reason || "host");
    ipcRenderer.on("pet:close-menu", listener);
    return () => {
      ipcRenderer.removeListener("pet:close-menu", listener);
    };
  },

  /** 监听主进程在菜单打开/关闭时下发的独立菜单画布扩展与桌宠锚点偏移 */
  onMenuCanvas(callback) {
    if (typeof callback !== "function") {
      return () => {};
    }
    const listener = (_event, payload) => callback(payload);
    ipcRenderer.on("pet:menu-canvas", listener);
    return () => {
      ipcRenderer.removeListener("pet:menu-canvas", listener);
    };
  },

  /** 敏感技能确认弹层开启/关闭时通知主进程：置顶显示并临时解除穿透 */
  setConfirmActive(active) {
    ipcRenderer.send("pet:confirm-active", Boolean(active));
  },

  /** 切换鼠标穿透开关（开启时：仅桌宠身体响应点击，其余透明处穿透） */
  togglePassthrough() {
    ipcRenderer.send("pet:toggle-passthrough");
  },

  /** 显式设置鼠标穿透开关 */
  setPassthrough(enabled) {
    ipcRenderer.send("pet:set-passthrough", Boolean(enabled));
  },

  /** 开始主进程级跨屏无抖动窗口拖拽 */
  startWindowDrag() {
    ipcRenderer.send("pet:drag-start");
  },

  /** 结束窗口拖拽 */
  endWindowDrag() {
    ipcRenderer.send("pet:drag-end");
  },

  /** 在桌宠位置弹出原生右键菜单 */
  openContextMenu() {
    ipcRenderer.send("pet:context-menu");
  },

  /** 调整窗口等比缩放比例（0.5 ~ 2.0）并持久化 */
  setScale(scale) {
    ipcRenderer.send("pet:set-scale", Number(scale));
  },

  /** 切换运行模式（"local" | "cloud" | "deepseek"）并持久化 */
  setMode(mode) {
    const next = mode === "cloud" || mode === "deepseek" ? mode : "local";
    ipcRenderer.send("pet:set-mode", next);
  },

  /** 打开设置与首次运行向导窗口 */
  openSettings() {
    ipcRenderer.send("pet:open-settings");
  },

  /** 退出桌面宠壳应用 */
  quit() {
    ipcRenderer.send("pet:quit");
  },

  /** 通过主进程安全读取本地动作包 manifest.json（避免 file:// fetch 受限） */
  loadMotionManifest(packId) {
    return ipcRenderer.invoke("pet:load-motion-manifest", typeof packId === "string" ? packId : "sample");
  },

  /** 通知主进程是否处于“关闭动作（静态 PNG）”模式，以同步托盘菜单勾选态 */
  setMotionDisabled(disabled) {
    ipcRenderer.send("pet:set-motion-disabled", Boolean(disabled));
  },

  /** 监听主进程（托盘菜单）发来的手动动作选择指令；clipId 为 null 表示恢复自动 */
  onManualMotion(callback) {
    if (typeof callback !== "function") {
      return () => {};
    }
    const listener = (_event, payload) => callback(payload);
    ipcRenderer.on("pet:manual-motion", listener);
    return () => {
      ipcRenderer.removeListener("pet:manual-motion", listener);
    };
  },

  /** 监听主进程（全局快捷键 Alt+Shift+S 或托盘菜单）发来的停止说话指令 */
  onStopSpeech(callback) {
    if (typeof callback !== "function") {
      return () => {};
    }
    const listener = (_event, source) => callback(source || "hotkey");
    ipcRenderer.on("pet:stop-speech", listener);
    return () => {
      ipcRenderer.removeListener("pet:stop-speech", listener);
    };
  },

  /** 监听主进程宿主状态同步：{ passthroughEnabled, ghostLock, alwaysOnTop, scale } */
  onStateChange(callback) {
    if (typeof callback !== "function") {
      return () => {};
    }
    const listener = (_event, state) => callback(state);
    ipcRenderer.on("pet:host-state", listener);
    ipcRenderer.send("pet:request-host-state");
    return () => {
      ipcRenderer.removeListener("pet:host-state", listener);
    };
  },
});
