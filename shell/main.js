"use strict";

const fs = require("fs");
const path = require("path");
const { pathToFileURL } = require("url");
const zlib = require("zlib");
const {
  app,
  BrowserWindow,
  Menu,
  Tray,
  dialog,
  globalShortcut,
  ipcMain,
  nativeImage,
  screen,
  shell,
} = require("electron");
const userData = require("./user-data");
const shortcutScanner = require("./shortcut-scanner");
const menuLayout = require("./web/menu-layout");
const { VoiceServiceManager, GptSovitsSidecar } = require("./runtime-manager");

const BASE_WINDOW_WIDTH = 340;
const BASE_WINDOW_HEIGHT = 420;
const MIN_SCALE = 0.5;
const MAX_SCALE = 2.0;
const SCALE_STEP = 0.1;
const DRAG_POLL_MS = 16;

let mainWindow = null;
let setupWindow = null;
let tray = null;
let dragTimer = null;
let dragOriginCursor = null;
let dragOriginBounds = null;
let menuSavedPetBounds = null;
let appPaths = null;
let appSources = null;
let voiceManager = null;
let gptSovitsSidecar = null;
let firstRunWizardActive = false;

const gotSingleInstanceLock = app.requestSingleInstanceLock();
if (!gotSingleInstanceLock) {
  app.quit();
}

function logMainError(kind, err) {
  const detail = err && err.stack ? err.stack : String(err || "unknown error");
  try {
    const logsDir = (appPaths && appPaths.logsDir) || path.join(userData.getUserDataDir(app), "logs");
    fs.mkdirSync(logsDir, { recursive: true });
    fs.appendFileSync(
      path.join(logsDir, "shell-main.log"),
      `[${new Date().toISOString()}] ${kind}: ${detail}\n`,
      "utf8"
    );
  } catch (_logErr) {
    // 忽略日志写入失败，绝不二次抛错
  }
}

process.on("uncaughtException", (err) => {
  logMainError("uncaughtException", err);
});

process.on("unhandledRejection", (reason) => {
  logMainError("unhandledRejection", reason);
});

function clampScale(value) {
  const num = Number(value);
  if (!Number.isFinite(num)) {
    return 1.0;
  }
  const clamped = Math.max(MIN_SCALE, Math.min(MAX_SCALE, num));
  return Math.round(clamped * 100) / 100;
}

function getShellStatePath() {
  if (appPaths && appPaths.shellStatePath) {
    return appPaths.shellStatePath;
  }
  return path.join(userData.getUserDataDir(app), "pet-shell-state.json");
}

function loadSavedScale() {
  const parsed = userData.readShellState(getShellStatePath());
  if (parsed && typeof parsed.scale === "number") {
    return clampScale(parsed.scale);
  }
  return 1.0;
}

function saveScale(scale) {
  userData.writeShellState(getShellStatePath(), { scale: clampScale(scale) });
}

function getAutoStartEnabled() {
  try {
    if (typeof app.getLoginItemSettings === "function") {
      const loginSettings = app.getLoginItemSettings();
      if (loginSettings && typeof loginSettings.openAtLogin === "boolean") {
        return loginSettings.openAtLogin;
      }
    }
  } catch (_err) {
    // fallback to saved shell state
  }
  const st = userData.readShellState(getShellStatePath());
  return Boolean(st && st.autoStart);
}

function setAutoStartEnabled(enabled) {
  const next = Boolean(enabled);
  hostState.autoStart = next;
  userData.writeShellState(getShellStatePath(), { autoStart: next });
  try {
    if (typeof app.setLoginItemSettings === "function" && app.isPackaged) {
      app.setLoginItemSettings({
        openAtLogin: next,
        openAsHidden: false,
      });
    }
  } catch (_err) {
    // 非打包或受限环境下仅持久化状态
  }
  refreshTrayMenu();
  return { ok: true, autoStart: next };
}

function getWindowSize(scale = hostState.scale) {
  const s = clampScale(scale);
  return {
    width: Math.round(BASE_WINDOW_WIDTH * s),
    height: Math.round(BASE_WINDOW_HEIGHT * s),
  };
}

const hostState = {
  passthroughEnabled: true, // 默认开启：除桌宠身体外透明区域鼠标穿透
  ghostLock: false,         // 游戏全穿透锁（Alt+Shift+P）：连身体也一并穿透
  confirmActive: false,     // 敏感技能确认弹窗激活时强制置顶且临时解除穿透
  menuOpen: false,          // 右键自定义菜单打开状态（打开期间支持点击外部/Esc 关闭，关闭即恢复非激活）
  alwaysOnTop: true,
  overBody: false,
  dragging: false,
  scale: 1.0,
  autoStart: false,
  manualLoop: false,        // 托盘手动动作菜单：false=播完恢复自动轮播，true=循环重复播放
  motionDisabled: false,    // 关闭动作：true=静态 PNG 展示，不播放任何动作/呼吸动画
  mode: "local",            // 运行模式：local（纯本地快速模式）| cloud（云端大脑模式）
};

let menuEscapeShortcutRegistered = false;

function unregisterMenuEscapeShortcut() {
  if (!menuEscapeShortcutRegistered) {
    return;
  }
  try {
    globalShortcut.unregister("Escape");
  } catch (_err) {
    // ignore
  }
  menuEscapeShortcutRegistered = false;
}

function expandWindowForMenuIfNeeded() {
  if (!mainWindow || mainWindow.isDestroyed()) {
    return;
  }
  const petBounds = menuSavedPetBounds ? Object.assign({}, menuSavedPetBounds) : mainWindow.getBounds();
  const display = screen.getDisplayMatching(petBounds);
  const workArea = display ? display.workArea : screen.getPrimaryDisplay().workArea;
  const layout = menuLayout.computeMenuCanvasBounds({
    petBounds,
    workArea,
    minWidth: menuLayout.MENU_MIN_VIEWPORT_WIDTH,
    minHeight: menuLayout.MENU_MIN_VIEWPORT_HEIGHT,
  });
  if (layout.expanded) {
    menuSavedPetBounds = petBounds;
    mainWindow.setBounds(layout.canvasBounds);
    mainWindow.webContents.send("pet:menu-canvas", {
      expanded: true,
      petOffset: layout.petOffset,
      petBounds,
      canvasBounds: layout.canvasBounds,
      expandSideX: layout.expandSideX,
      expandSideY: layout.expandSideY,
    });
  } else if (menuSavedPetBounds) {
    menuSavedPetBounds = null;
    mainWindow.webContents.send("pet:menu-canvas", {
      expanded: false,
      petOffset: null,
    });
  }
}

function restoreWindowAfterMenu() {
  if (!menuSavedPetBounds) {
    return;
  }
  const saved = menuSavedPetBounds;
  menuSavedPetBounds = null;
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.setBounds(saved);
    mainWindow.webContents.send("pet:menu-canvas", {
      expanded: false,
      petOffset: null,
    });
  }
}

function setMenuOpenState(open) {
  const next = Boolean(open);
  if (hostState.menuOpen === next) {
    if (!next) {
      restoreWindowAfterMenu();
      unregisterMenuEscapeShortcut();
      ensurePetNonActivating();
    }
    return;
  }
  hostState.menuOpen = next;
  if (next) {
    expandWindowForMenuIfNeeded();
    if (mainWindow && !mainWindow.isDestroyed()) {
      // 仅在菜单打开期间临时允许聚焦，使点击窗口外桌面/其他应用可立即触发 blur 关闭菜单
      if (typeof mainWindow.setFocusable === "function") {
        mainWindow.setFocusable(true);
      }
      if (typeof mainWindow.focus === "function") {
        mainWindow.focus();
      }
    }
    try {
      if (!menuEscapeShortcutRegistered) {
        menuEscapeShortcutRegistered = Boolean(
          globalShortcut.register("Escape", () => {
            if (hostState.menuOpen && mainWindow && !mainWindow.isDestroyed()) {
              mainWindow.webContents.send("pet:close-menu", "escape");
            }
            setMenuOpenState(false);
          })
        );
      }
    } catch (_err) {
      menuEscapeShortcutRegistered = false;
    }
  } else {
    restoreWindowAfterMenu();
    unregisterMenuEscapeShortcut();
    ensurePetNonActivating();
  }
  syncMousePassthrough();
}

function ensurePetNonActivating() {
  if (!mainWindow || mainWindow.isDestroyed()) {
    return;
  }
  if (hostState.menuOpen) {
    return;
  }
  // 恢复严格非激活浮窗（WS_EX_NOACTIVATE）：点击麦克风/确认层/桌宠绝不抢占外部应用前台焦点
  if (
    typeof mainWindow.isFocused === "function" &&
    mainWindow.isFocused() &&
    typeof mainWindow.blur === "function"
  ) {
    mainWindow.blur();
  }
  if (typeof mainWindow.setFocusable === "function") {
    mainWindow.setFocusable(false);
  }
}

// =====================================================================
// 纯代码生成 16x16 PNG 托盘图标（零外部图标文件）
// =====================================================================

function crc32(buf) {
  let crc = 0xffffffff;
  for (let i = 0; i < buf.length; i += 1) {
    crc ^= buf[i];
    for (let bit = 0; bit < 8; bit += 1) {
      crc = (crc >>> 1) ^ (crc & 1 ? 0xedb88320 : 0);
    }
  }
  return (crc ^ 0xffffffff) >>> 0;
}

function pngChunk(type, data) {
  const typeBuf = Buffer.from(type, "ascii");
  const lenBuf = Buffer.alloc(4);
  lenBuf.writeUInt32BE(data.length, 0);
  const crcInput = Buffer.concat([typeBuf, data]);
  const crcBuf = Buffer.alloc(4);
  crcBuf.writeUInt32BE(crc32(crcInput), 0);
  return Buffer.concat([lenBuf, typeBuf, data, crcBuf]);
}

function createGeneratedTrayImage() {
  const w = 16;
  const h = 16;
  const raw = Buffer.alloc(h * (1 + w * 4));
  for (let y = 0; y < h; y += 1) {
    const rowOff = y * (1 + w * 4);
    raw[rowOff] = 0; // Filter type 0 (None)
    for (let x = 0; x < w; x += 1) {
      const px = rowOff + 1 + x * 4;
      const dx = x - 7.5;
      const dy = y - 7.5;
      const dist = Math.sqrt(dx * dx + dy * dy);
      if (dist <= 6.6) {
        // 水蓝色圆润小鱼儿徽章 + 高光点
        const highlight = (x - 5.2) * (x - 5.2) + (y - 5.0) * (y - 5.0) <= 2.6;
        raw[px] = highlight ? 235 : 79;      // R
        raw[px + 1] = highlight ? 250 : 195; // G
        raw[px + 2] = highlight ? 255 : 247; // B
        raw[px + 3] = dist > 5.8 ? 190 : 255;
      }
    }
  }
  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(w, 0);
  ihdr.writeUInt32BE(h, 4);
  ihdr[8] = 8; // bit depth
  ihdr[9] = 6; // RGBA
  ihdr[10] = 0;
  ihdr[11] = 0;
  ihdr[12] = 0;

  const signature = Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]);
  const idat = zlib.deflateSync(raw);
  const pngBuf = Buffer.concat([
    signature,
    pngChunk("IHDR", ihdr),
    pngChunk("IDAT", idat),
    pngChunk("IEND", Buffer.alloc(0)),
  ]);
  return nativeImage.createFromBuffer(pngBuf);
}

// =====================================================================
// 窗口穿透、置顶与跨屏拖拽同步
// =====================================================================

function syncMousePassthrough() {
  if (!mainWindow || mainWindow.isDestroyed()) {
    return;
  }
  if (hostState.confirmActive || hostState.menuOpen) {
    // 敏感技能确认弹窗或右键菜单激活时，强制解除穿透，保证点击菜单项与菜单外遮罩均可靠响应
    mainWindow.setIgnoreMouseEvents(false);
    return;
  }
  if (hostState.ghostLock) {
    mainWindow.setIgnoreMouseEvents(true, { forward: true });
    return;
  }
  if (!hostState.passthroughEnabled) {
    mainWindow.setIgnoreMouseEvents(false);
    return;
  }
  // 智能穿透模式：在桌宠身体/控件上或拖拽时不穿透，其余透明处穿透并转发 mousemove
  const interactive = hostState.dragging || hostState.overBody;
  if (interactive) {
    mainWindow.setIgnoreMouseEvents(false);
  } else {
    mainWindow.setIgnoreMouseEvents(true, { forward: true });
  }
}

function broadcastHostState() {
  if (!mainWindow || mainWindow.isDestroyed()) {
    return;
  }
  mainWindow.webContents.send("pet:host-state", {
    passthroughEnabled: hostState.passthroughEnabled,
    ghostLock: hostState.ghostLock,
    alwaysOnTop: hostState.alwaysOnTop,
    scale: hostState.scale,
    mode: hostState.mode,
    motionDisabled: hostState.motionDisabled,
  });
  refreshTrayMenu();
}

async function setServiceMode(nextMode) {
  const mode = userData.normalizeServiceMode(nextMode);
  hostState.mode = mode;
  if (appPaths && appPaths.configPath) {
    try {
      userData.saveServiceMode(appPaths.configPath, mode);
    } catch (err) {
      logMainError("saveServiceMode", err);
    }
  }
  broadcastHostState();
  if (voiceManager && (app.isPackaged || process.env.XIAOYUER_AUTO_START_VOICE === "1")) {
    try {
      await voiceManager.restart();
    } catch (err) {
      logMainError("voiceManager.restart(setServiceMode)", err);
    }
  }
  return { ok: true, mode };
}

function setWindowScale(nextScale, options) {
  const opts = options || {};
  const shouldPersist = opts.persist !== false;
  const prevScale = hostState.scale;
  const clamped = clampScale(nextScale);
  const changed = clamped !== prevScale;
  hostState.scale = clamped;
  const { width, height } = getWindowSize(clamped);

  if (shouldPersist) {
    saveScale(clamped);
    logMainError(
      "scale-save",
      `scale=${clamped.toFixed(2)} (prev=${prevScale.toFixed(2)}, size=${width}x${height}, state=${getShellStatePath()})`
    );
  }

  // 仅缩放桌宠主窗口（mainWindow），与设置窗口（setupWindow）位置/尺寸完全解耦
  if (mainWindow && !mainWindow.isDestroyed()) {
    const curBounds = menuSavedPetBounds ? Object.assign({}, menuSavedPetBounds) : mainWindow.getBounds();
    // 以右下角为锚点缩放，避免靠边桌宠放大后溢出屏幕右下角
    let nx = Math.round(curBounds.x + curBounds.width - width);
    let ny = Math.round(curBounds.y + curBounds.height - height);
    const display = screen.getDisplayMatching(curBounds);
    const workArea = display ? display.workArea : screen.getPrimaryDisplay().workArea;
    nx = Math.max(workArea.x, Math.min(workArea.x + workArea.width - width, nx));
    ny = Math.max(workArea.y, Math.min(workArea.y + workArea.height - height, ny));
    const nextPetBounds = { x: nx, y: ny, width, height };
    if (hostState.menuOpen) {
      const layout = menuLayout.computeMenuCanvasBounds({
        petBounds: nextPetBounds,
        workArea,
        minWidth: menuLayout.MENU_MIN_VIEWPORT_WIDTH,
        minHeight: menuLayout.MENU_MIN_VIEWPORT_HEIGHT,
      });
      if (layout.expanded) {
        menuSavedPetBounds = nextPetBounds;
        mainWindow.setBounds(layout.canvasBounds);
        mainWindow.webContents.send("pet:menu-canvas", {
          expanded: true,
          petOffset: layout.petOffset,
          petBounds: nextPetBounds,
          canvasBounds: layout.canvasBounds,
          expandSideX: layout.expandSideX,
          expandSideY: layout.expandSideY,
        });
      } else {
        menuSavedPetBounds = null;
        mainWindow.setBounds(nextPetBounds);
        mainWindow.webContents.send("pet:menu-canvas", {
          expanded: false,
          petOffset: null,
        });
      }
    } else {
      mainWindow.setBounds(nextPetBounds);
    }
  }
  if (changed) {
    broadcastHostState();
  }
  return { ok: true, scale: clamped, width, height, persisted: shouldPersist };
}

function stopWindowDrag() {
  if (dragTimer !== null) {
    clearInterval(dragTimer);
    dragTimer = null;
  }
  dragOriginCursor = null;
  dragOriginBounds = null;
  if (hostState.dragging) {
    hostState.dragging = false;
    syncMousePassthrough();
  }
}

function startWindowDrag() {
  if (!mainWindow || mainWindow.isDestroyed() || hostState.ghostLock) {
    return;
  }
  stopWindowDrag();
  dragOriginCursor = screen.getCursorScreenPoint();
  dragOriginBounds = mainWindow.getBounds();
  hostState.dragging = true;
  syncMousePassthrough();

  dragTimer = setInterval(() => {
    if (!mainWindow || mainWindow.isDestroyed() || !dragOriginCursor || !dragOriginBounds) {
      stopWindowDrag();
      return;
    }
    const cur = screen.getCursorScreenPoint();
    const nx = Math.round(dragOriginBounds.x + (cur.x - dragOriginCursor.x));
    const ny = Math.round(dragOriginBounds.y + (cur.y - dragOriginCursor.y));
    // 固定当前缩放后的宽高，防止跨不同 DPI 显示器（PC 主屏 <-> 平板扩展屏）时窗口缩放变形
    const { width, height } = getWindowSize();
    mainWindow.setBounds({
      x: nx,
      y: ny,
      width,
      height,
    });
  }, DRAG_POLL_MS);
}

function moveToPrimaryBottomRight() {
  if (!mainWindow || mainWindow.isDestroyed()) {
    return;
  }
  const workArea = screen.getPrimaryDisplay().workArea;
  const { width, height } = getWindowSize();
  const x = Math.round(workArea.x + workArea.width - width - 36);
  const y = Math.round(workArea.y + workArea.height - height - 24);
  mainWindow.setBounds({ x, y, width, height });
}

const MANUAL_CLIP_LABELS = {
  idle_calm_01: "待机行礼",
  idle_stretch_01: "伸懒腰",
  listening_focus_01: "专注倾听",
  emotion_happy_01: "开心跳",
  emotion_happy_02: "咯咯笑",
  emotion_excited_01: "兴奋挥手",
  emotion_excited_02: "兴奋欢呼",
  emotion_shy_01: "害羞",
  emotion_sad_01: "傲娇噘嘴",
  emotion_sleepy_01: "打哈欠",
  emotion_sleepy_02: "打盹",
  emotion_calm_01: "平静转圈",
  thinking_tilt_01: "思考照镜子",
  interact_drag_01: "吓一跳",
};

const MANUAL_MENU_ORDER = [
  "idle_calm_01",
  "idle_stretch_01",
  "listening_focus_01",
  "emotion_happy_01",
  "emotion_happy_02",
  "emotion_excited_01",
  "emotion_shy_01",
  "emotion_sad_01",
  "emotion_sleepy_01",
  "emotion_sleepy_02",
  "emotion_calm_01",
  "thinking_tilt_01",
  "interact_drag_01",
  "emotion_excited_02",
];

function isAliasClipId(id) {
  return /^speaking_/.test(id) || id === "idle_calm_02";
}

function getTrayMotionMenuItems() {
  const manifest = loadMotionManifestSafe("sample");
  const rawClips = manifest && Array.isArray(manifest.clips) ? manifest.clips : [];
  const byFile = Object.create(null);
  for (let i = 0; i < rawClips.length; i += 1) {
    const c = rawClips[i];
    if (!c || typeof c.id !== "string" || !c.id.trim()) {
      continue;
    }
    const key = c.file || c.id;
    const prev = byFile[key];
    if (!prev) {
      byFile[key] = c;
      continue;
    }
    const prevScore = (isAliasClipId(prev.id) ? 0 : 2) + (MANUAL_CLIP_LABELS[prev.id] ? 1 : 0);
    const curScore = (isAliasClipId(c.id) ? 0 : 2) + (MANUAL_CLIP_LABELS[c.id] ? 1 : 0);
    if (curScore > prevScore) {
      byFile[key] = c;
    }
  }
  const unique = Object.keys(byFile).map((k) => byFile[k]);
  unique.sort((a, b) => {
    const ia = MANUAL_MENU_ORDER.indexOf(a.id);
    const ib = MANUAL_MENU_ORDER.indexOf(b.id);
    const sa = ia === -1 ? 999 : ia;
    const sb = ib === -1 ? 999 : ib;
    if (sa !== sb) {
      return sa - sb;
    }
    return a.id.localeCompare(b.id);
  });
  return unique.map((c) => ({
    id: c.id,
    label: (typeof c.label === "string" && c.label.trim()) || MANUAL_CLIP_LABELS[c.id] || c.id,
  }));
}

function sendManualMotion(clipId, options) {
  if (!mainWindow || mainWindow.isDestroyed()) {
    return;
  }
  const opts = options || {};
  if (opts.disableMotion === true) {
    hostState.motionDisabled = true;
    mainWindow.webContents.send("pet:manual-motion", {
      disableMotion: true,
      loop: hostState.manualLoop,
    });
    refreshTrayMenu();
    return;
  }
  hostState.motionDisabled = false;
  const payload =
    typeof clipId === "string"
      ? { clipId, loop: typeof opts.loop === "boolean" ? opts.loop : hostState.manualLoop, disableMotion: false }
      : { clipId: null, loop: hostState.manualLoop, disableMotion: false };
  mainWindow.webContents.send("pet:manual-motion", payload);
  refreshTrayMenu();
}

function buildManualMotionSubmenu() {
  const items = getTrayMotionMenuItems();
  const submenu = [
    {
      label: "恢复自动（随机轮播全部日常动作）",
      click: () => sendManualMotion(null),
    },
    {
      label: "关闭动作（静态图，无动作）",
      type: "checkbox",
      checked: hostState.motionDisabled,
      click: () => sendManualMotion(null, { disableMotion: true }),
    },
    {
      label: "循环播放手动动作（关闭=播完恢复自动）",
      type: "checkbox",
      checked: hostState.manualLoop,
      click: () => {
        hostState.manualLoop = !hostState.manualLoop;
        if (mainWindow && !mainWindow.isDestroyed()) {
          mainWindow.webContents.send("pet:manual-motion", {
            setLoopOnly: true,
            loop: hostState.manualLoop,
          });
        }
        refreshTrayMenu();
      },
    },
    { type: "separator" },
  ];
  for (let i = 0; i < items.length; i += 1) {
    const item = items[i];
    submenu.push({
      label: item.label,
      click: () => sendManualMotion(item.id, { loop: hostState.manualLoop }),
    });
  }
  return submenu;
}

function sendStopSpeech(source) {
  if (!mainWindow || mainWindow.isDestroyed()) {
    return;
  }
  mainWindow.webContents.send("pet:stop-speech", typeof source === "string" ? source : "hotkey");
}

function buildContextMenu() {
  return Menu.buildFromTemplate([
    {
      label: "停止说话（闭嘴）",
      accelerator: "Alt+Shift+S",
      click: () => sendStopSpeech("tray"),
    },
    { type: "separator" },
    {
      label: "手动动作",
      submenu: buildManualMotionSubmenu(),
    },
    {
      label: `运行模式（当前：${hostState.mode === "cloud" ? "云端大脑" : hostState.mode === "deepseek" ? "DeepSeek 直连" : "纯本地"}）`,
      submenu: [
        {
          label: "纯本地模式（快速测速，不连云端）",
          type: "radio",
          checked: hostState.mode === "local",
          click: () => setServiceMode("local"),
        },
        {
          label: "DeepSeek 直连模式（OpenAI 兼容流式对话）",
          type: "radio",
          checked: hostState.mode === "deepseek",
          click: () => setServiceMode("deepseek"),
        },
        {
          label: "云端大脑模式（连接 AstrBot）",
          type: "radio",
          checked: hostState.mode === "cloud",
          click: () => setServiceMode("cloud"),
        },
      ],
    },
    { type: "separator" },
    {
      label: "智能鼠标穿透（仅身体可点）",
      type: "checkbox",
      checked: hostState.passthroughEnabled,
      accelerator: "Alt+Shift+C",
      click: () => {
        hostState.passthroughEnabled = !hostState.passthroughEnabled;
        if (!hostState.passthroughEnabled) {
          hostState.ghostLock = false;
        }
        syncMousePassthrough();
        broadcastHostState();
      },
    },
    {
      label: "游戏全穿透锁（连身体也穿透）",
      type: "checkbox",
      checked: hostState.ghostLock,
      accelerator: "Alt+Shift+P",
      click: () => {
        hostState.ghostLock = !hostState.ghostLock;
        syncMousePassthrough();
        broadcastHostState();
      },
    },
    {
      label: "窗口始终置顶",
      type: "checkbox",
      checked: hostState.alwaysOnTop,
      click: () => {
        hostState.alwaysOnTop = !hostState.alwaysOnTop;
        if (mainWindow && !mainWindow.isDestroyed()) {
          mainWindow.setAlwaysOnTop(hostState.alwaysOnTop, "screen-saver");
        }
        broadcastHostState();
      },
    },
    { type: "separator" },
    {
      label: `放大桌宠（当前 ${Math.round(hostState.scale * 100)}%）`,
      enabled: hostState.scale < MAX_SCALE,
      click: () => setWindowScale(hostState.scale + SCALE_STEP),
    },
    {
      label: "缩小桌宠",
      enabled: hostState.scale > MIN_SCALE,
      click: () => setWindowScale(hostState.scale - SCALE_STEP),
    },
    {
      label: "恢复默认大小（100%）",
      enabled: hostState.scale !== 1.0,
      click: () => setWindowScale(1.0),
    },
    { type: "separator" },
    {
      label: "移回主屏右下角",
      click: () => moveToPrimaryBottomRight(),
    },
    { type: "separator" },
    {
      label: "开机自启动",
      type: "checkbox",
      checked: hostState.autoStart,
      click: () => setAutoStartEnabled(!hostState.autoStart),
    },
    {
      label: "设置与引导…",
      click: () => openSetupWindow(false),
    },
    {
      label: "打开用户数据目录",
      click: () => {
        if (appPaths && appPaths.userDataDir) {
          shell.openPath(appPaths.userDataDir);
        }
      },
    },
    { type: "separator" },
    {
      label: "退出小鱼儿桌宠",
      click: () => app.quit(),
    },
  ]);
}

function refreshTrayMenu() {
  if (!tray) {
    return;
  }
  const modeText = hostState.ghostLock
    ? "全穿透锁定中（Alt+Shift+P 解锁）"
    : hostState.passthroughEnabled
      ? "智能穿透（身体可拖拽）"
      : "普通窗口模式";
  tray.setToolTip(`小鱼儿桌宠 · ${modeText}`);
  tray.setContextMenu(buildContextMenu());
}

// =====================================================================
// 主窗口与生命周期
// =====================================================================

function createPetWindow() {
  const workArea = screen.getPrimaryDisplay().workArea;
  const { width, height } = getWindowSize();
  const initX = Math.round(workArea.x + workArea.width - width - 36);
  const initY = Math.round(workArea.y + workArea.height - height - 24);

  // 非激活浮窗设计（对应 Windows WS_EX_NOACTIVATE）：
  // focusable: false + show: false + showInactive()，避免桌宠出现、点击、确认弹窗或隐藏时
  // 抢占外部应用（如 ZCode 输入框）的前台焦点与光标（caret）。
  mainWindow = new BrowserWindow({
    x: initX,
    y: initY,
    width,
    height,
    transparent: true,
    frame: false,
    alwaysOnTop: true,
    focusable: false,
    skipTaskbar: true,
    show: false,
    hasShadow: false,
    resizable: false,
    maximizable: false,
    fullscreenable: false,
    backgroundColor: "#00000000",
    title: "小鱼儿桌宠",
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      backgroundThrottling: false,
    },
  });

  mainWindow.setAlwaysOnTop(true, "screen-saver");

  const showPetInactive = () => {
    if (!mainWindow || mainWindow.isDestroyed()) {
      return;
    }
    if (!mainWindow.isVisible()) {
      if (typeof mainWindow.showInactive === "function") {
        mainWindow.showInactive();
      } else {
        mainWindow.show();
      }
    }
  };

  mainWindow.once("ready-to-show", showPetInactive);

  // 禁止打开任何外部远程链接
  mainWindow.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
  mainWindow.webContents.on("will-navigate", (event) => {
    event.preventDefault();
  });

  mainWindow.loadFile(path.join(__dirname, "web", "index.html"));

  mainWindow.webContents.on("did-finish-load", () => {
    showPetInactive();
    syncMousePassthrough();
    broadcastHostState();
  });

  mainWindow.on("blur", () => {
    stopWindowDrag();
    if (hostState.menuOpen) {
      if (mainWindow && !mainWindow.isDestroyed()) {
        mainWindow.webContents.send("pet:close-menu", "blur");
      }
      setMenuOpenState(false);
    }
  });

  mainWindow.on("closed", () => {
    stopWindowDrag();
    mainWindow = null;
  });
}

function registerShortcuts() {
  globalShortcut.register("Alt+Shift+P", () => {
    hostState.ghostLock = !hostState.ghostLock;
    stopWindowDrag();
    syncMousePassthrough();
    broadcastHostState();
  });

  globalShortcut.register("Alt+Shift+C", () => {
    hostState.passthroughEnabled = !hostState.passthroughEnabled;
    if (!hostState.passthroughEnabled) {
      hostState.ghostLock = false;
    }
    syncMousePassthrough();
    broadcastHostState();
  });

  globalShortcut.register("Alt+Shift+S", () => {
    sendStopSpeech("hotkey");
  });
}

const PACK_ID_PATTERN = /^[A-Za-z0-9_-]{1,64}$/;

function openSetupWindow(isFirstRun) {
  firstRunWizardActive = Boolean(isFirstRun);
  if (setupWindow && !setupWindow.isDestroyed()) {
    setupWindow.show();
    setupWindow.focus();
    return;
  }
  setupWindow = new BrowserWindow({
    width: 580,
    height: 680,
    minWidth: 480,
    minHeight: 520,
    resizable: true,
    minimizable: true,
    maximizable: false,
    autoHideMenuBar: true,
    title: isFirstRun ? "小鱼儿桌宠 · 首次运行向导" : "小鱼儿桌宠 · 设置",
    webPreferences: {
      preload: path.join(__dirname, "setup-preload.js"),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  });
  setupWindow.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
  setupWindow.webContents.on("will-navigate", (event) => {
    event.preventDefault();
  });
  setupWindow.loadFile(path.join(__dirname, "setup.html"));
  setupWindow.on("closed", () => {
    setupWindow = null;
  });
}

function readManifestFromRoot(motionsRoot, safeId, attachFileBaseUrl) {
  const resolvedRoot = path.resolve(motionsRoot);
  const packDir = path.resolve(resolvedRoot, safeId);
  if (packDir !== resolvedRoot && !packDir.startsWith(resolvedRoot + path.sep)) {
    return null;
  }
  const manifestPath = path.resolve(packDir, "manifest.json");
  if (!manifestPath.startsWith(packDir + path.sep)) {
    return null;
  }
  try {
    const raw = fs.readFileSync(manifestPath, "utf8");
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object") {
      return null;
    }
    if (Array.isArray(parsed.clips)) {
      parsed.clips = parsed.clips.filter((clip) => {
        if (!clip || typeof clip.file !== "string") {
          return false;
        }
        const trimmed = clip.file.trim();
        if (
          !trimmed ||
          trimmed.startsWith("/") ||
          trimmed.startsWith("\\") ||
          trimmed.includes("\\") ||
          /^[a-z][a-z0-9+.-]*:/i.test(trimmed) ||
          !trimmed.toLowerCase().endsWith(".webm")
        ) {
          return false;
        }
        const clipPath = path.resolve(packDir, trimmed);
        if (!clipPath.startsWith(packDir + path.sep)) {
          return false;
        }
        try {
          return fs.statSync(clipPath).isFile();
        } catch (_err) {
          return false;
        }
      });
    }
    if (attachFileBaseUrl) {
      parsed._baseUrl = pathToFileURL(packDir).href;
    }
    return parsed;
  } catch (_err) {
    return null;
  }
}

function loadMotionManifestSafe(packId) {
  const safeId =
    typeof packId === "string" && PACK_ID_PATTERN.test(packId.trim())
      ? packId.trim()
      : "sample";

  // 优先读取用户数据目录 %APPDATA%/XiaoYuErPet/motions/<packId>
  if (appPaths && appPaths.motionsDir) {
    const userManifest = readManifestFromRoot(appPaths.motionsDir, safeId, true);
    if (userManifest && Array.isArray(userManifest.clips) && userManifest.clips.length > 0) {
      return userManifest;
    }
  }

  // 回退到应用内置动作目录（打包态不含非商用 sample/*.webm，clips 为空时渲染器自动回退 PNG）
  const motionsRoot = path.resolve(__dirname, "web", "motions");
  return readManifestFromRoot(motionsRoot, safeId, false);
}

function registerIpcHandlers() {
  ipcMain.handle("pet:load-motion-manifest", (_event, packId) => {
    return loadMotionManifestSafe(packId);
  });

  ipcMain.on("pet:over-body", (_event, overBody) => {
    const next = Boolean(overBody);
    if (hostState.overBody !== next) {
      hostState.overBody = next;
      syncMousePassthrough();
    }
  });

  ipcMain.on("pet:menu-open", (_event, open) => {
    setMenuOpenState(open);
  });

  ipcMain.on("pet:confirm-active", (_event, active) => {
    const next = Boolean(active);
    hostState.confirmActive = next;
    if (next && mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.setAlwaysOnTop(true, "screen-saver");
      // 非激活窗口（focusable: false / WS_EX_NOACTIVATE）始终使用 showInactive()，
      // 展示确认弹层或点击【允许】时绝不抢夺外部应用（如 ZCode）前台焦点与输入光标。
      if (typeof mainWindow.showInactive === "function") {
        mainWindow.showInactive();
      }
      if (typeof mainWindow.moveTop === "function") {
        mainWindow.moveTop();
      }
    } else if (!next && mainWindow && !mainWindow.isDestroyed()) {
      // 隐藏/关闭确认条时仅恢复置顶级别与穿透状态，绝不调用 focus()/show() 抢占焦点
      mainWindow.setAlwaysOnTop(hostState.alwaysOnTop, "screen-saver");
      if (
        typeof mainWindow.isFocused === "function" &&
        mainWindow.isFocused() &&
        typeof mainWindow.blur === "function"
      ) {
        mainWindow.blur();
      }
    }
    syncMousePassthrough();
  });

  ipcMain.on("pet:set-motion-disabled", (_event, disabled) => {
    const next = Boolean(disabled);
    if (hostState.motionDisabled !== next) {
      hostState.motionDisabled = next;
      refreshTrayMenu();
    }
  });

  ipcMain.on("pet:toggle-passthrough", () => {
    if (hostState.ghostLock) {
      hostState.ghostLock = false;
      hostState.passthroughEnabled = true;
    } else {
      hostState.passthroughEnabled = !hostState.passthroughEnabled;
    }
    syncMousePassthrough();
    broadcastHostState();
  });

  ipcMain.on("pet:set-passthrough", (_event, enabled) => {
    hostState.passthroughEnabled = Boolean(enabled);
    if (!hostState.passthroughEnabled) {
      hostState.ghostLock = false;
    }
    syncMousePassthrough();
    broadcastHostState();
  });

  ipcMain.on("pet:drag-start", () => {
    startWindowDrag();
  });

  ipcMain.on("pet:drag-end", () => {
    stopWindowDrag();
  });

  ipcMain.on("pet:context-menu", () => {
    if (mainWindow && !mainWindow.isDestroyed()) {
      buildContextMenu().popup({ window: mainWindow });
    }
  });

  ipcMain.on("pet:request-host-state", () => {
    broadcastHostState();
  });

  ipcMain.on("pet:set-scale", (_event, scale) => {
    setWindowScale(scale);
  });

  ipcMain.on("pet:set-mode", (_event, mode) => {
    setServiceMode(mode);
  });

  ipcMain.on("pet:open-settings", () => {
    openSetupWindow(false);
  });

  ipcMain.on("pet:quit", () => {
    stopWindowDrag();
    app.quit();
  });

  // 设置与首次运行向导 IPC
  ipcMain.handle("setup:load", () => {
    const cfg = appPaths ? userData.readUserConfig(appPaths.configPath) : {};
    const st = userData.readShellState(getShellStatePath());
    return {
      isFirstRun: firstRunWizardActive,
      userDataDir: appPaths ? appPaths.userDataDir : "",
      settings: userData.extractWizardSettings(
        cfg,
        Object.assign({}, st, { autoStart: hostState.autoStart, scale: hostState.scale })
      ),
      whitelist: userData.extractWhitelistSettings(cfg),
    };
  });

  ipcMain.handle("setup:set-scale", (_event, payload) => {
    const data = payload && typeof payload === "object" ? payload : { scale: payload };
    return setWindowScale(data.scale, { persist: data.persist !== false });
  });

  ipcMain.handle("setup:whitelist-pick-folder", async () => {
    try {
      const targetWin = setupWindow && !setupWindow.isDestroyed() ? setupWindow : mainWindow;
      let defaultPath = "";
      try {
        defaultPath = app.getPath("desktop");
      } catch (_err) {
        defaultPath = "";
      }
      const picked = await dialog.showOpenDialog(targetWin, {
        title: "选择要批量扫描应用的文件夹（支持桌面快捷方式 .lnk 与 .exe）",
        defaultPath: defaultPath || undefined,
        properties: ["openDirectory"],
      });
      if (picked.canceled || !Array.isArray(picked.filePaths) || picked.filePaths.length === 0) {
        return { ok: true, canceled: true, items: [], scannedCount: 0, skippedDangerousCount: 0, errorCount: 0 };
      }
      const res = await shortcutScanner.scanFolderForApps(picked.filePaths[0], {
        checkExists: true,
        maxDepth: 4,
        chunkSize: 20,
        itemTimeoutMs: 1500,
        totalTimeoutMs: 15000,
      });
      logMainError(
        "whitelist-pick-folder",
        `folder=${picked.filePaths[0]} items=${(res.items || []).length} scanned=${res.scannedCount || 0}`
      );
      return res;
    } catch (err) {
      logMainError("whitelist-pick-folder", err);
      return {
        ok: false,
        error: err ? err.message : "扫描文件夹失败",
        items: [],
        scannedCount: 0,
        skippedDangerousCount: 0,
        errorCount: 1,
      };
    }
  });

  ipcMain.handle("setup:whitelist-pick-files", async () => {
    try {
      const targetWin = setupWindow && !setupWindow.isDestroyed() ? setupWindow : mainWindow;
      let defaultPath = "";
      try {
        defaultPath = app.getPath("desktop");
      } catch (_err) {
        defaultPath = "";
      }
      const picked = await dialog.showOpenDialog(targetWin, {
        title: "选择桌面快捷方式（.lnk）或应用程序（.exe）",
        defaultPath: defaultPath || undefined,
        properties: ["openFile", "multiSelections"],
        filters: [
          { name: "快捷方式与应用程序 (*.lnk, *.exe)", extensions: ["lnk", "exe"] },
          { name: "所有文件 (*.*)", extensions: ["*"] },
        ],
      });
      if (picked.canceled || !Array.isArray(picked.filePaths) || picked.filePaths.length === 0) {
        return { ok: true, canceled: true, items: [], rejected: [] };
      }
      const res = await shortcutScanner.resolvePickedAppFiles(picked.filePaths, {
        checkExists: true,
        resolveShortcutNames: true,
        electronApp: app,
      });
      logMainError(
        "whitelist-pick-files",
        `picked=${picked.filePaths.length} resolved=${(res.items || []).length} rejected=${(res.rejected || []).length}`
      );
      return res;
    } catch (err) {
      logMainError("whitelist-pick-files", err);
      return {
        ok: false,
        error: err ? err.message : "选择文件失败",
        items: [],
        rejected: [],
      };
    }
  });

  ipcMain.handle("setup:whitelist-resolve-files", async (_event, filePaths) => {
    try {
      const list = Array.isArray(filePaths) ? filePaths : [];
      const res = await shortcutScanner.resolvePickedAppFiles(list, {
        checkExists: true,
        resolveShortcutNames: true,
        electronApp: app,
      });
      logMainError(
        "whitelist-resolve-files",
        `input=${list.length} resolved=${(res.items || []).length} rejected=${(res.rejected || []).length}`
      );
      return res;
    } catch (err) {
      logMainError("whitelist-resolve-files", err);
      return {
        ok: false,
        error: err ? err.message : "解析文件失败",
        items: [],
        rejected: [],
      };
    }
  });

  ipcMain.handle("setup:whitelist-scan", async () => {
    try {
      return await shortcutScanner.scanInstalledShortcuts({
        electronApp: app,
        checkExists: true,
        includeIcons: true,
        chunkSize: 20,
        itemTimeoutMs: 1500,
        iconTimeoutMs: 1500,
        totalTimeoutMs: 15000,
      });
    } catch (err) {
      logMainError("whitelist-scan", err);
      return {
        ok: false,
        error: err ? err.message : "扫描快捷方式失败",
        items: [],
        scannedCount: 0,
        errorCount: 1,
        timedOut: false,
      };
    }
  });

  ipcMain.handle("setup:whitelist-save", async (_event, payload) => {
    if (!appPaths) {
      return { ok: false, error: "用户数据目录尚未初始化" };
    }
    try {
      const updated = userData.saveWhitelistConfig(appPaths.configPath, payload || {});
      const wlSummary = userData.extractWhitelistSettings(updated);
      const enabledNames = wlSummary.entries.filter((e) => e.enabled !== false).map((e) => e.name);
      logMainError(
        "whitelist-save",
        `saved ${enabledNames.length} enabled apps to ${appPaths.configPath}: [${enabledNames.join(", ")}]`
      );
      return {
        ok: true,
        configPath: appPaths.configPath,
        whitelist: wlSummary,
      };
    } catch (err) {
      logMainError("whitelist-save-error", err);
      return { ok: false, error: err ? err.message : "保存白名单失败" };
    }
  });

  ipcMain.handle("setup:save", async (_event, payload) => {
    if (!appPaths) {
      return { ok: false, error: "用户数据目录尚未初始化" };
    }
    try {
      const updated = userData.applyWizardSettings(appPaths.configPath, payload);
      hostState.mode = userData.resolveServiceMode(updated);
      if (payload && typeof payload.autoStart === "boolean") {
        setAutoStartEnabled(payload.autoStart);
      }
      broadcastHostState();
      userData.writeShellState(getShellStatePath(), { setupDismissed: true });
      firstRunWizardActive = false;
      if (voiceManager && (app.isPackaged || process.env.XIAOYUER_AUTO_START_VOICE === "1")) {
        await voiceManager.restart();
      }
      return { ok: true };
    } catch (err) {
      return { ok: false, error: err ? err.message : "保存配置失败" };
    }
  });

  ipcMain.handle("setup:dismiss", () => {
    userData.writeShellState(getShellStatePath(), { setupDismissed: true });
    firstRunWizardActive = false;
    return { ok: true };
  });

  ipcMain.handle("setup:pick-gptsovits-dir", async () => {
    const targetWin = setupWindow && !setupWindow.isDestroyed() ? setupWindow : mainWindow;
    const res = await dialog.showOpenDialog(targetWin, {
      title: "选择本机 GPT-SoVITS 安装目录",
      properties: ["openDirectory"],
    });
    if (res.canceled || !Array.isArray(res.filePaths) || res.filePaths.length === 0) {
      return "";
    }
    return res.filePaths[0];
  });

  ipcMain.handle("setup:gptsovits-status", async (_event, baseUrl) => {
    if (!gptSovitsSidecar) {
      return { running: false, reason: "not_initialized" };
    }
    return gptSovitsSidecar.checkStatus(baseUrl);
  });

  ipcMain.handle("setup:gptsovits-start", async (_event, payload) => {
    if (!gptSovitsSidecar) {
      return { ok: false, error: "Sidecar 控制器未初始化" };
    }
    return gptSovitsSidecar.start(payload || {});
  });

  ipcMain.handle("setup:voice-status", async () => {
    if (!voiceManager) {
      return { running: false, managed: false, external: false };
    }
    return voiceManager.getStatus();
  });

  ipcMain.handle("setup:voice-restart", async () => {
    if (!voiceManager) {
      return { ok: false, error: "语音服务管理器未初始化" };
    }
    return voiceManager.restart();
  });

  ipcMain.handle("setup:set-autostart", (_event, enabled) => {
    return setAutoStartEnabled(Boolean(enabled));
  });

  ipcMain.handle("setup:open-userdata-dir", async () => {
    if (appPaths && appPaths.userDataDir) {
      await shell.openPath(appPaths.userDataDir);
      return { ok: true };
    }
    return { ok: false };
  });

  ipcMain.on("setup:close", () => {
    if (setupWindow && !setupWindow.isDestroyed()) {
      setupWindow.close();
    }
  });
}

if (gotSingleInstanceLock) {
  app.on("second-instance", () => {
    if (mainWindow && !mainWindow.isDestroyed()) {
      // 桌宠主窗为非激活窗口（WS_EX_NOACTIVATE），二次唤醒仅无焦点显示，不抢占前台输入
      if (typeof mainWindow.showInactive === "function") {
        mainWindow.showInactive();
      } else {
        mainWindow.show();
      }
      if (typeof mainWindow.moveTop === "function") {
        mainWindow.moveTop();
      }
    } else if (setupWindow && !setupWindow.isDestroyed()) {
      setupWindow.show();
      setupWindow.focus();
    }
  });

  app.whenReady().then(async () => {
    const seeded = userData.seedUserData(app);
    appPaths = seeded.paths;
    appSources = seeded.sources;

    hostState.scale = loadSavedScale();
    hostState.autoStart = getAutoStartEnabled();

    const cfg = userData.readUserConfig(appPaths.configPath);
    hostState.mode = userData.resolveServiceMode(cfg);
    const shellCfg = cfg && typeof cfg.shell === "object" && cfg.shell ? cfg.shell : {};
    voiceManager = new VoiceServiceManager({
      pythonExe: appSources.pythonExe,
      backendDir: appSources.backendDir,
      configPath: appPaths.configPath,
      logsDir: appPaths.logsDir,
      wsHost: shellCfg.host || "127.0.0.1",
      wsPort: shellCfg.port || 18766,
    });
    gptSovitsSidecar = new GptSovitsSidecar({
      logsDir: appPaths.logsDir,
    });

    registerIpcHandlers();
    createPetWindow();

    try {
      tray = new Tray(createGeneratedTrayImage());
      tray.on("double-click", () => moveToPrimaryBottomRight());
      refreshTrayMenu();
    } catch (_err) {
      // 某些无托盘环境安全忽略
    }

    registerShortcuts();

    const shellState = userData.readShellState(getShellStatePath());
    const needsSetup = userData.needsFirstRunSetup(cfg, shellState);
    if (needsSetup) {
      openSetupWindow(true);
    } else if (app.isPackaged || process.env.XIAOYUER_AUTO_START_VOICE === "1") {
      await voiceManager.start();
    }
  });

  app.on("before-quit", () => {
    if (voiceManager) {
      voiceManager.stop();
    }
  });

  app.on("will-quit", () => {
    stopWindowDrag();
    unregisterMenuEscapeShortcut();
    if (voiceManager) {
      voiceManager.stop();
    }
    globalShortcut.unregisterAll();
  });

  app.on("window-all-closed", () => {
    app.quit();
  });
}
