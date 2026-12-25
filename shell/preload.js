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

  /** 切换运行模式（"local" | "cloud"）并持久化 */
  setMode(mode) {
    ipcRenderer.send("pet:set-mode", mode === "cloud" ? "cloud" : "local");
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

  /** 监听主进程（托盘菜单）发来的手动动作选择指令；clipId 为 null 表示恢复自动 */
  onManualMotion(callback) {
    if (typeof callback !== "function") {
      return () => {};
    }
    const listener = (_event, clipId) => callback(clipId);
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
