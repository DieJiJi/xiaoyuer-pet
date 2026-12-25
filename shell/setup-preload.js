"use strict";

const { contextBridge, ipcRenderer } = require("electron");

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
  saveWhitelist(payload) {
    return ipcRenderer.invoke("setup:whitelist-save", payload);
  },
  closeWindow() {
    ipcRenderer.send("setup:close");
  },
});
