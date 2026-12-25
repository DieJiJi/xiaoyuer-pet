"use strict";

const { contextBridge, ipcRenderer, webUtils } = require("electron");

contextBridge.exposeInMainWorld("petSetup", {
  loadState() {
    return ipcRenderer.invoke("setup:load");
  },
  saveSettings(payload) {
    return ipcRenderer.invoke("setup:save", payload);
  },
  dismissWizard() {
    return ipcRenderer.invoke("setup:dismiss");
  },
  pickGptSovitsDir() {
    return ipcRenderer.invoke("setup:pick-gptsovits-dir");
  },
  checkGptSovitsStatus(baseUrl) {
    return ipcRenderer.invoke("setup:gptsovits-status", baseUrl);
  },
  startGptSovits(payload) {
    return ipcRenderer.invoke("setup:gptsovits-start", payload);
  },
  getVoiceStatus() {
    return ipcRenderer.invoke("setup:voice-status");
  },
  restartVoiceService() {
    return ipcRenderer.invoke("setup:voice-restart");
  },
  setAutoStart(enabled) {
    return ipcRenderer.invoke("setup:set-autostart", Boolean(enabled));
  },
  openUserDataDir() {
    return ipcRenderer.invoke("setup:open-userdata-dir");
  },
  scanWhitelistShortcuts() {
    return ipcRenderer.invoke("setup:whitelist-scan");
  },
  pickWhitelistFolder() {
    return ipcRenderer.invoke("setup:whitelist-pick-folder");
  },
  pickWhitelistFiles() {
    return ipcRenderer.invoke("setup:whitelist-pick-files");
  },
  resolveWhitelistFiles(filePaths) {
    return ipcRenderer.invoke("setup:whitelist-resolve-files", Array.isArray(filePaths) ? filePaths : []);
  },
  getPathForFile(file) {
    try {
      if (webUtils && typeof webUtils.getPathForFile === "function") {
        return webUtils.getPathForFile(file) || "";
      }
    } catch (_err) {
      // fallback below
    }
    return file && typeof file.path === "string" ? file.path : "";
  },
  saveWhitelist(payload) {
    return ipcRenderer.invoke("setup:whitelist-save", payload);
  },
  setPetScale(scale, options) {
    return ipcRenderer.invoke("setup:set-scale", {
      scale: Number(scale),
      persist: !(options && options.persist === false),
    });
  },
  closeWindow() {
    ipcRenderer.send("setup:close");
  },
});
