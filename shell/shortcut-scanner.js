"use strict";

const fs = require("fs");
const path = require("path");

// 与 whitelist.py 中的 DENY_EXE_NAMES 保持同步，绝不向用户推荐危险系统/命令行程序
const DENY_EXE_NAMES = new Set([
  "cmd.exe", "powershell.exe", "powershell_ise.exe", "pwsh.exe", "wt.exe",
  "bash.exe", "wsl.exe", "conhost.exe",
  "wscript.exe", "cscript.exe", "mshta.exe", "rundll32.exe", "regsvr32.exe",
  "msiexec.exe", "installutil.exe", "msbuild.exe", "certutil.exe", "bitsadmin.exe",
  "regedit.exe", "regedt32.exe", "reg.exe", "gpedit.exe", "mmc.exe",
  "control.exe", "systemsettings.exe", "sysdm.cpl", "taskmgr.exe", "taskkill.exe",
  "diskpart.exe", "format.com", "format.exe", "cipher.exe", "vssadmin.exe",
  "bcdedit.exe", "shutdown.exe", "schtasks.exe", "sc.exe", "net.exe", "net1.exe",
  "netsh.exe", "icacls.exe", "takeown.exe", "explorer.exe",
]);

// 过滤卸载、帮助、说明、安装、修复、更新、诊断类快捷方式
const FILTER_NAME_RE = /(?:uninstall|uninst|unins\d*|卸载|删除程序|移除|help|帮助|manual|手册|readme|自述|documentation|文档说明|updater|update|更新程序|升级|setup|install|安装程序|repair|修复|诊断|troubleshoot|license|许可协议|release\s*notes|website|官方网站|主页|反馈|feedback|crash\s*report)/i;
const FILTER_EXE_RE = /(?:^unins\d*\.exe$|uninstall|uninst|updater\.exe$|update\.exe$|setup\.exe$|install\.exe$|helper\.exe$|crashpad|crashreport|squirrel\.exe$|elevate\.exe$)/i;

const FORBIDDEN_PATH_CHARS_RE = /["\n\r\0|&<>^]/;

// MS-SHLLINK 常量
const LNK_HEADER_SIZE = 0x4c;
const LNK_CLSID = Buffer.from([
  0x01, 0x14, 0x02, 0x00, 0x00, 0x00, 0x00, 0x00,
  0xc0, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x46,
]);
const MAX_LNK_FILE_BYTES = 1024 * 1024; // 1MB 上限，防止畸形大文件阻塞
const DEFAULT_CHUNK_SIZE = 20;
const DEFAULT_ITEM_TIMEOUT_MS = 1500;
const DEFAULT_ICON_TIMEOUT_MS = 1500;
const DEFAULT_TOTAL_TIMEOUT_MS = 15000;
const DEFAULT_MAX_SHORTCUTS = 1000;
const MAX_ERROR_SAMPLES = 20;

function yieldToEventLoop() {
  return new Promise((resolve) => setImmediate(resolve));
}

function withTimeout(promise, timeoutMs, timeoutMessage) {
  const ms = Number(timeoutMs);
  if (!Number.isFinite(ms) || ms <= 0) {
    return Promise.resolve(promise);
  }
  let timer = null;
  const timeoutPromise = new Promise((_resolve, reject) => {
    timer = setTimeout(() => {
      reject(new Error(timeoutMessage || `operation timed out after ${ms}ms`));
    }, ms);
  });
  return Promise.race([Promise.resolve(promise), timeoutPromise]).finally(() => {
    if (timer) {
      clearTimeout(timer);
    }
  });
}

function expandWindowsEnvVars(rawPath) {
  if (typeof rawPath !== "string" || !rawPath.includes("%")) {
    return rawPath;
  }
  return rawPath.replace(/%([^%]+)%/g, (match, varName) => {
    const target = String(varName || "").trim();
    if (!target) {
      return match;
    }
    if (Object.prototype.hasOwnProperty.call(process.env, target)) {
      return process.env[target] || match;
    }
    const lower = target.toLowerCase();
    for (const key of Object.keys(process.env)) {
      if (key.toLowerCase() === lower) {
        return process.env[key] || match;
      }
    }
    return match;
  });
}

function readNullTerminatedUtf16(buf, offset, maxEnd) {
  const endLimit = Math.min(buf.length, typeof maxEnd === "number" ? maxEnd : buf.length);
  if (offset < 0 || offset >= endLimit) {
    return "";
  }
  let pos = offset;
  while (pos + 1 < endLimit) {
    if (buf[pos] === 0 && buf[pos + 1] === 0) {
      break;
    }
    pos += 2;
  }
  return buf.slice(offset, pos).toString("utf16le").replace(/\0+$/, "");
}

let _gbkDecoder = null;
function decodeAnsiBytes(slice) {
  if (!slice || slice.length === 0) {
    return "";
  }
  let isAscii = true;
  for (let i = 0; i < slice.length; i += 1) {
    if (slice[i] >= 0x80) {
      isAscii = false;
      break;
    }
  }
  if (isAscii) {
    return slice.toString("ascii");
  }
  // 中文 Windows 快捷方式的 LinkInfo/StringData ANSI 字段使用系统代码页（GBK/GB18030）
  try {
    if (!_gbkDecoder && typeof TextDecoder === "function") {
      _gbkDecoder = new TextDecoder("gb18030", { fatal: false });
    }
    if (_gbkDecoder) {
      const decoded = _gbkDecoder.decode(slice).replace(/\0+$/, "");
      if (decoded && !decoded.includes("\uFFFD")) {
        return decoded;
      }
    }
  } catch (_err) {
    // fallback below
  }
  try {
    const utf8 = slice.toString("utf8").replace(/\0+$/, "");
    if (utf8 && !utf8.includes("\uFFFD")) {
      return utf8;
    }
  } catch (_err) {
    // ignore
  }
  return "";
}

function readNullTerminatedAsciiOrUtf8(buf, offset, maxEnd) {
  const endLimit = Math.min(buf.length, typeof maxEnd === "number" ? maxEnd : buf.length);
  if (offset < 0 || offset >= endLimit) {
    return "";
  }
  let pos = offset;
  while (pos < endLimit && buf[pos] !== 0) {
    pos += 1;
  }
  const slice = buf.slice(offset, pos);
  return decodeAnsiBytes(slice);
}

/**
 * 纯 JavaScript 解析 Windows .lnk（MS-SHLLINK）二进制格式。
 * 绝不调用 Electron 原生 shell.readShortcutLink，彻底避免某些 MSIX/UWP/损坏快捷方式引发的
 * Chromium/Electron 主进程原生崩溃（EXIT_CODE=-36861）。
 */
function parseLnkBuffer(buf, lnkPath) {
  if (!Buffer.isBuffer(buf) || buf.length < LNK_HEADER_SIZE) {
    throw new Error("invalid shortcut: file too small");
  }
  const headerSize = buf.readUInt32LE(0);
  if (headerSize !== LNK_HEADER_SIZE) {
    throw new Error(`invalid shortcut header size: 0x${headerSize.toString(16)}`);
  }
  if (!buf.slice(4, 20).equals(LNK_CLSID)) {
    throw new Error("invalid shortcut CLSID");
  }

  const linkFlags = buf.readUInt32LE(20);
  const hasLinkTargetIDList = Boolean(linkFlags & 0x00000001);
  const hasLinkInfo = Boolean(linkFlags & 0x00000002);
  const hasName = Boolean(linkFlags & 0x00000004);
  const hasRelativePath = Boolean(linkFlags & 0x00000008);
  const hasWorkingDir = Boolean(linkFlags & 0x00000010);
  const hasArguments = Boolean(linkFlags & 0x00000020);
  const hasIconLocation = Boolean(linkFlags & 0x00000040);
  const isUnicode = Boolean(linkFlags & 0x00000080);

  let offset = LNK_HEADER_SIZE;

  // 1. 跳过 LinkTargetIDList
  if (hasLinkTargetIDList) {
    if (offset + 2 > buf.length) {
      throw new Error("truncated shortcut: LinkTargetIDList header");
    }
    const idListSize = buf.readUInt16LE(offset);
    offset += 2 + idListSize;
    if (offset > buf.length) {
      throw new Error("truncated shortcut: LinkTargetIDList body");
    }
  }

  // 2. 解析 LinkInfo
  let linkInfoUnicodePath = "";
  let linkInfoAsciiPath = "";
  if (hasLinkInfo) {
    if (offset + 4 > buf.length) {
      throw new Error("truncated shortcut: LinkInfo size");
    }
    const linkInfoStart = offset;
    const linkInfoSize = buf.readUInt32LE(offset);
    if (linkInfoSize < 28 || linkInfoStart + linkInfoSize > buf.length) {
      throw new Error("invalid shortcut: LinkInfo size out of range");
    }
    const linkInfoEnd = linkInfoStart + linkInfoSize;
    const linkInfoHeaderSize = buf.readUInt32LE(linkInfoStart + 4);
    const linkInfoFlags = buf.readUInt32LE(linkInfoStart + 8);
    const hasVolumeAndLocal = Boolean(linkInfoFlags & 0x00000001);

    if (hasVolumeAndLocal) {
      const localBaseOffset = buf.readUInt32LE(linkInfoStart + 16);
      const commonSuffixOffset = buf.readUInt32LE(linkInfoStart + 24);

      if (linkInfoHeaderSize >= 0x24 && linkInfoStart + 36 <= linkInfoEnd) {
        const localBaseUniOffset = buf.readUInt32LE(linkInfoStart + 28);
        const commonSuffixUniOffset = buf.readUInt32LE(linkInfoStart + 32);
        if (localBaseUniOffset > 0 && linkInfoStart + localBaseUniOffset < linkInfoEnd) {
          const baseUni = readNullTerminatedUtf16(buf, linkInfoStart + localBaseUniOffset, linkInfoEnd);
          const suffixUni =
            commonSuffixUniOffset > 0 && linkInfoStart + commonSuffixUniOffset < linkInfoEnd
              ? readNullTerminatedUtf16(buf, linkInfoStart + commonSuffixUniOffset, linkInfoEnd)
              : "";
          linkInfoUnicodePath = suffixUni ? path.win32.join(baseUni, suffixUni) : baseUni;
        }
      }

      if (localBaseOffset > 0 && linkInfoStart + localBaseOffset < linkInfoEnd) {
        const baseAscii = readNullTerminatedAsciiOrUtf8(buf, linkInfoStart + localBaseOffset, linkInfoEnd);
        const suffixAscii =
          commonSuffixOffset > 0 && linkInfoStart + commonSuffixOffset < linkInfoEnd
            ? readNullTerminatedAsciiOrUtf8(buf, linkInfoStart + commonSuffixOffset, linkInfoEnd)
            : "";
        if (baseAscii) {
          linkInfoAsciiPath = suffixAscii ? path.win32.join(baseAscii, suffixAscii) : baseAscii;
        }
      }
    }
    offset = linkInfoEnd;
  }

  // 3. 解析 StringData
  const readStringData = () => {
    if (offset + 2 > buf.length) {
      return "";
    }
    const countChars = buf.readUInt16LE(offset);
    offset += 2;
    const byteLen = isUnicode ? countChars * 2 : countChars;
    if (offset + byteLen > buf.length) {
      offset = buf.length;
      return "";
    }
    const raw = buf.slice(offset, offset + byteLen);
    offset += byteLen;
    if (isUnicode) {
      return raw.toString("utf16le").replace(/\0+$/, "");
    }
    return decodeAnsiBytes(raw).replace(/\0+$/, "");
  };

  if (hasName) readStringData();
  const relativePath = hasRelativePath ? readStringData() : "";
  const workingDir = hasWorkingDir ? readStringData() : "";
  const args = hasArguments ? readStringData() : "";
  if (hasIconLocation) readStringData();

  // 4. 解析 ExtraData（优先提取 EnvironmentVariableDataBlock 0xA0000001 中的 UTF-16LE 路径）
  let envUnicodePath = "";
  let envAsciiPath = "";
  while (offset + 4 <= buf.length) {
    const blockSize = buf.readUInt32LE(offset);
    if (blockSize < 4) {
      break;
    }
    if (offset + blockSize > buf.length) {
      break;
    }
    if (blockSize >= 8) {
      const blockSig = buf.readUInt32LE(offset + 4);
      if (blockSig === 0xa0000001 && blockSize >= 788) {
        envAsciiPath = readNullTerminatedAsciiOrUtf8(buf, offset + 8, offset + 268);
        envUnicodePath = readNullTerminatedUtf16(buf, offset + 268, offset + 788);
      }
    }
    offset += blockSize;
  }

  // 5. 组装最优目标路径（优先 UTF-16LE，支持中文目录；其次相对路径解析，最后纯 ASCII）
  let resolvedRelPath = "";
  if (relativePath && typeof lnkPath === "string" && lnkPath.trim()) {
    try {
      resolvedRelPath = path.win32.resolve(path.win32.dirname(lnkPath), relativePath);
    } catch (_err) {
      resolvedRelPath = "";
    }
  }

  const candidates = [
    linkInfoUnicodePath,
    envUnicodePath,
    resolvedRelPath,
    linkInfoAsciiPath,
    envAsciiPath,
  ]
    .map((p) => expandWindowsEnvVars(String(p || "").trim()))
    .filter(Boolean);

  let target = "";
  for (const cand of candidates) {
    if (!cand.startsWith("\\\\")) {
      target = cand;
      break;
    }
  }

  return {
    target,
    args: args || "",
    cwd: expandWindowsEnvVars(workingDir || ""),
  };
}

/**
 * 同步/安全读取并解析本地 .lnk 文件（纯 JS 解析，永不触发原生崩溃）。
 */
function readShortcutLinkSafe(lnkPath) {
  if (typeof lnkPath !== "string" || !lnkPath.trim()) {
    throw new Error("empty shortcut path");
  }
  const st = fs.statSync(lnkPath);
  if (!st.isFile()) {
    throw new Error("shortcut is not a regular file");
  }
  if (st.size < LNK_HEADER_SIZE || st.size > MAX_LNK_FILE_BYTES) {
    throw new Error(`shortcut size out of range: ${st.size}`);
  }
  const buf = fs.readFileSync(lnkPath);
  return parseLnkBuffer(buf, lnkPath);
}

function normalizeExePath(exePath) {
  if (typeof exePath !== "string") {
    return "";
  }
  return path.win32.normalize(exePath.trim()).toLowerCase();
}

function isSafeExeTarget(exePath, options) {
  const opts = options || {};
  const checkExists = opts.checkExists !== false;
  if (typeof exePath !== "string" || !exePath.trim()) {
    return false;
  }
  const trimmed = exePath.trim();
  if (FORBIDDEN_PATH_CHARS_RE.test(trimmed)) {
    return false;
  }
  // 跳过 UNC 网络路径，避免离线共享导致同步/原生阻塞或崩溃
  if (trimmed.startsWith("\\\\")) {
    return false;
  }
  if (!path.win32.isAbsolute(trimmed) && !path.isAbsolute(trimmed)) {
    return false;
  }
  const base = path.win32.basename(trimmed).toLowerCase();
  if (!base.endsWith(".exe")) {
    return false;
  }
  if (DENY_EXE_NAMES.has(base)) {
    return false;
  }
  if (FILTER_EXE_RE.test(base)) {
    return false;
  }
  if (checkExists) {
    try {
      return fs.statSync(trimmed).isFile();
    } catch (_err) {
      return false;
    }
  }
  return true;
}

function isFilteredShortcutName(displayName) {
  if (typeof displayName !== "string" || !displayName.trim()) {
    return true;
  }
  return FILTER_NAME_RE.test(displayName.trim());
}

function cleanShortcutDisplayName(lnkFilePath) {
  const base = path.basename(lnkFilePath, path.extname(lnkFilePath));
  return base
    .replace(/\s*-\s*(?:快捷方式|Shortcut)$/i, "")
    .replace(/\s+/g, " ")
    .trim();
}

function getDefaultScanRoots(electronApp) {
  const roots = [];
  const addRoot = (dir, source) => {
    if (typeof dir === "string" && dir.trim()) {
      const resolved = path.resolve(dir.trim());
      if (!roots.some((r) => r.dir.toLowerCase() === resolved.toLowerCase())) {
        roots.push({ dir: resolved, source });
      }
    }
  };

  if (electronApp && typeof electronApp.getPath === "function") {
    try {
      addRoot(electronApp.getPath("desktop"), "desktop");
    } catch (_err) {
      // ignore
    }
  }
  if (process.env.USERPROFILE) {
    addRoot(path.join(process.env.USERPROFILE, "Desktop"), "desktop");
  }
  if (process.env.PUBLIC) {
    addRoot(path.join(process.env.PUBLIC, "Desktop"), "public_desktop");
  }
  if (process.env.APPDATA) {
    addRoot(path.join(process.env.APPDATA, "Microsoft", "Windows", "Start Menu", "Programs"), "start_menu");
  }
  if (process.env.ProgramData) {
    addRoot(path.join(process.env.ProgramData, "Microsoft", "Windows", "Start Menu", "Programs"), "public_start_menu");
  }
  return roots;
}

async function collectLnkFilesAsync(rootDir, maxDepth, maxCount, deadlineMs) {
  const found = [];
  let dirErrors = 0;
  const limitDepth = typeof maxDepth === "number" ? maxDepth : 4;
  const limitCount = typeof maxCount === "number" && maxCount > 0 ? maxCount : DEFAULT_MAX_SHORTCUTS;

  if (!rootDir) {
    return { files: found, dirErrors };
  }

  let exists = false;
  try {
    exists = fs.existsSync(rootDir);
  } catch (_err) {
    return { files: found, dirErrors: 1 };
  }
  if (!exists) {
    return { files: found, dirErrors };
  }

  const queue = [{ dir: rootDir, depth: 0 }];
  let steps = 0;

  while (queue.length > 0 && found.length < limitCount) {
    if (deadlineMs && Date.now() >= deadlineMs) {
      break;
    }
    const { dir: curDir, depth } = queue.shift();
    if (depth > limitDepth) {
      continue;
    }
    let entries;
    try {
      entries = await fs.promises.readdir(curDir, { withFileTypes: true });
    } catch (_err) {
      dirErrors += 1;
      continue;
    }
    for (const entry of entries) {
      if (found.length >= limitCount) {
        break;
      }
      const fullPath = path.join(curDir, entry.name);
      try {
        if (entry.isDirectory()) {
          if (!entry.isSymbolicLink()) {
            queue.push({ dir: fullPath, depth: depth + 1 });
          }
        } else if (entry.isFile() && entry.name.toLowerCase().endsWith(".lnk")) {
          found.push(fullPath);
        }
      } catch (_err) {
        dirErrors += 1;
      }
    }
    steps += 1;
    if (steps % 10 === 0) {
      await yieldToEventLoop();
    }
  }
  return { files: found, dirErrors };
}

function sourcePriority(source) {
  switch (source) {
    case "desktop":
      return 4;
    case "public_desktop":
      return 3;
    case "start_menu":
      return 2;
    case "public_start_menu":
      return 1;
    default:
      return 0;
  }
}

function shouldReplaceCandidate(prev, cur) {
  const pScore = sourcePriority(prev.source);
  const cScore = sourcePriority(cur.source);
  if (cScore !== pScore) {
    return cScore > pScore;
  }
  return cur.name.length < prev.name.length;
}

function isIconExtractablePath(exePath) {
  if (typeof exePath !== "string" || !exePath.trim()) {
    return false;
  }
  const lower = exePath.toLowerCase();
  // 跳过受保护 UWP WindowsApps 路径与 UNC 路径，防止系统图标提取挂起或异常
  if (lower.startsWith("\\\\") || lower.includes("\\windowsapps\\")) {
    return false;
  }
  return true;
}

/**
 * 扫描桌面与开始菜单快捷方式，去重并过滤危险/卸载/帮助项，可选提取图标。
 *
 * 容错与防崩溃保证：
 * - 默认使用纯 JS MS-SHLLINK 解析器（readShortcutLinkSafe），绝不调用易在 Electron 主进程
 *   触发原生崩溃的 shell.readShortcutLink；
 * - 逐项 try/catch + 单项超时 + 整体超时 + 异步分块让出事件循环；
 * - 任意单条损坏快捷方式或图标提取失败仅计入 errorCount，绝不中断扫描或导致主进程崩溃，
 *   始终返回部分结果（partial results）与错误计数（errorCount）。
 */
async function scanInstalledShortcuts(options) {
  const opts = options || {};
  const roots = Array.isArray(opts.roots) ? opts.roots : getDefaultScanRoots(opts.electronApp);
  const readLink =
    typeof opts.readShortcutLink === "function"
      ? opts.readShortcutLink
      : readShortcutLinkSafe;

  const checkExists = opts.checkExists !== false;
  const includeIcons = opts.includeIcons !== false;
  const chunkSize =
    typeof opts.chunkSize === "number" && opts.chunkSize > 0
      ? Math.floor(opts.chunkSize)
      : DEFAULT_CHUNK_SIZE;
  const itemTimeoutMs =
    typeof opts.itemTimeoutMs === "number" && opts.itemTimeoutMs > 0
      ? opts.itemTimeoutMs
      : DEFAULT_ITEM_TIMEOUT_MS;
  const iconTimeoutMs =
    typeof opts.iconTimeoutMs === "number" && opts.iconTimeoutMs > 0
      ? opts.iconTimeoutMs
      : DEFAULT_ICON_TIMEOUT_MS;
  const totalTimeoutMs =
    typeof opts.totalTimeoutMs === "number" && opts.totalTimeoutMs > 0
      ? opts.totalTimeoutMs
      : DEFAULT_TOTAL_TIMEOUT_MS;
  const maxShortcuts =
    typeof opts.maxShortcuts === "number" && opts.maxShortcuts > 0
      ? Math.floor(opts.maxShortcuts)
      : DEFAULT_MAX_SHORTCUTS;

  const deadlineMs = Date.now() + totalTimeoutMs;
  const byExePath = new Map();
  let scannedCount = 0;
  let errorCount = 0;
  let timedOut = false;
  const errorSamples = [];

  const recordError = (stage, targetPath, err) => {
    errorCount += 1;
    if (errorSamples.length < MAX_ERROR_SAMPLES) {
      errorSamples.push({
        stage,
        path: String(targetPath || ""),
        error: err && err.message ? String(err.message) : String(err || "unknown error"),
      });
    }
  };

  // 1. 异步收集所有 .lnk 路径
  const allTargets = [];
  for (const root of roots) {
    if (Date.now() >= deadlineMs) {
      timedOut = true;
      break;
    }
    if (!root || !root.dir) {
      continue;
    }
    const remaining = maxShortcuts - allTargets.length;
    if (remaining <= 0) {
      break;
    }
    try {
      const { files, dirErrors } = await collectLnkFilesAsync(root.dir, 4, remaining, deadlineMs);
      if (dirErrors > 0) {
        errorCount += dirErrors;
      }
      for (const lnkPath of files) {
        allTargets.push({ lnkPath, source: root.source || "unknown" });
      }
    } catch (err) {
      recordError("walk", root.dir, err);
    }
  }

  // 2. 异步分块解析每条快捷方式（单条容错 + 单条超时 + 整体超时）
  for (let i = 0; i < allTargets.length; i += chunkSize) {
    if (Date.now() >= deadlineMs) {
      timedOut = true;
      break;
    }
    const chunk = allTargets.slice(i, i + chunkSize);
    for (const entry of chunk) {
      if (Date.now() >= deadlineMs) {
        timedOut = true;
        break;
      }
      scannedCount += 1;
      const { lnkPath, source } = entry;
      const displayName = cleanShortcutDisplayName(lnkPath);
      if (isFilteredShortcutName(displayName)) {
        continue;
      }
      let linkInfo;
      try {
        const rawResult = readLink(lnkPath);
        if (rawResult && typeof rawResult.then === "function") {
          linkInfo = await withTimeout(rawResult, itemTimeoutMs, "shortcut parse timeout");
        } else {
          linkInfo = rawResult;
        }
      } catch (err) {
        recordError("parse", lnkPath, err);
        continue;
      }
      const target = linkInfo && typeof linkInfo.target === "string" ? linkInfo.target.trim() : "";
      if (!target) {
        continue;
      }
      let safe = false;
      try {
        safe = isSafeExeTarget(target, { checkExists });
      } catch (err) {
        recordError("validate", target, err);
        continue;
      }
      if (!safe) {
        continue;
      }
      const exeKey = normalizeExePath(target);
      const item = {
        name: displayName,
        path: target,
        exeName: path.win32.basename(target),
        source,
        shortcutPath: lnkPath,
        icon: "",
      };
      const prev = byExePath.get(exeKey);
      if (!prev || shouldReplaceCandidate(prev, item)) {
        byExePath.set(exeKey, item);
      }
    }
    await yieldToEventLoop();
  }

  const items = Array.from(byExePath.values()).sort((a, b) =>
    a.name.localeCompare(b.name, "zh-CN")
  );

  // 3. 可选提取应用图标（低并发分块 + 单项超时 + 逐项容错，超时立即保留已得部分结果）
  if (includeIcons && !timedOut && items.length > 0) {
    const iconFn =
      typeof opts.getFileIcon === "function"
        ? opts.getFileIcon
        : opts.electronApp && typeof opts.electronApp.getFileIcon === "function"
          ? async (exePath) => {
              if (!isIconExtractablePath(exePath)) {
                return "";
              }
              const img = await opts.electronApp.getFileIcon(exePath, { size: "small" });
              return img && typeof img.toDataURL === "function" ? img.toDataURL() : "";
            }
          : null;

    if (iconFn) {
      const ICON_BATCH_SIZE = 4;
      for (let i = 0; i < items.length; i += ICON_BATCH_SIZE) {
        if (Date.now() >= deadlineMs) {
          timedOut = true;
          break;
        }
        const slice = items.slice(i, i + ICON_BATCH_SIZE);
        await Promise.all(
          slice.map(async (item) => {
            try {
              const dataUrl = await withTimeout(
                iconFn(item.path),
                iconTimeoutMs,
                "icon extraction timeout"
              );
              if (typeof dataUrl === "string" && dataUrl.startsWith("data:image/")) {
                item.icon = dataUrl;
              }
            } catch (err) {
              item.icon = "";
              recordError("icon", item.path, err);
            }
          })
        );
        await yieldToEventLoop();
      }
    }
  }

  return {
    ok: true,
    items,
    scannedCount,
    errorCount,
    timedOut,
    errors: errorSamples,
  };
}

async function collectAppFilesAsync(rootDir, maxDepth, maxCount, deadlineMs) {
  const found = [];
  let dirErrors = 0;
  const limitDepth = typeof maxDepth === "number" ? maxDepth : 4;
  const limitCount = typeof maxCount === "number" && maxCount > 0 ? maxCount : DEFAULT_MAX_SHORTCUTS;

  if (!rootDir) {
    return { files: found, dirErrors };
  }

  let exists = false;
  try {
    exists = fs.existsSync(rootDir);
  } catch (_err) {
    return { files: found, dirErrors: 1 };
  }
  if (!exists) {
    return { files: found, dirErrors };
  }

  const queue = [{ dir: rootDir, depth: 0 }];
  let steps = 0;

  while (queue.length > 0 && found.length < limitCount) {
    if (deadlineMs && Date.now() >= deadlineMs) {
      break;
    }
    const { dir: curDir, depth } = queue.shift();
    if (depth > limitDepth) {
      continue;
    }
    let entries;
    try {
      entries = await fs.promises.readdir(curDir, { withFileTypes: true });
    } catch (_err) {
      dirErrors += 1;
      continue;
    }
    for (const entry of entries) {
      if (found.length >= limitCount) {
        break;
      }
      const fullPath = path.join(curDir, entry.name);
      try {
        if (entry.isDirectory()) {
          if (!entry.isSymbolicLink()) {
            queue.push({ dir: fullPath, depth: depth + 1 });
          }
        } else if (entry.isFile()) {
          const lower = entry.name.toLowerCase();
          if (lower.endsWith(".exe") || lower.endsWith(".lnk")) {
            found.push(fullPath);
          }
        }
      } catch (_err) {
        dirErrors += 1;
      }
    }
    steps += 1;
    if (steps % 10 === 0) {
      await yieldToEventLoop();
    }
  }
  return { files: found, dirErrors };
}

function cleanExeDisplayName(exeFilePath) {
  const base = path.win32.basename(exeFilePath, path.win32.extname(exeFilePath));
  return base.replace(/\s+/g, " ").trim();
}

function classifyRejectedExe(exePath, options) {
  const opts = options || {};
  const checkExists = opts.checkExists !== false;
  if (typeof exePath !== "string" || !exePath.trim()) {
    return "empty_path";
  }
  const trimmed = exePath.trim();
  if (FORBIDDEN_PATH_CHARS_RE.test(trimmed)) {
    return "forbidden_chars";
  }
  if (trimmed.startsWith("\\\\")) {
    return "unc_path";
  }
  if (!path.win32.isAbsolute(trimmed) && !path.isAbsolute(trimmed)) {
    return "not_absolute";
  }
  const base = path.win32.basename(trimmed).toLowerCase();
  if (!base.endsWith(".exe")) {
    return "not_exe";
  }
  if (DENY_EXE_NAMES.has(base)) {
    return "dangerous_exe";
  }
  if (opts.filterAuxiliary !== false && FILTER_EXE_RE.test(base)) {
    return "auxiliary_exe";
  }
  if (checkExists) {
    try {
      if (!fs.statSync(trimmed).isFile()) {
        return "not_found";
      }
    } catch (_err) {
      return "not_found";
    }
  }
  return null;
}

/**
 * 浏览任意文件夹批量扫描 .exe 和 .lnk，去重并过滤危险程序与卸载/更新/安装辅助项。
 */
async function scanFolderForApps(folderPath, options) {
  const opts = options || {};
  if (typeof folderPath !== "string" || !folderPath.trim()) {
    return {
      ok: false,
      error: "文件夹路径为空",
      items: [],
      scannedCount: 0,
      skippedDangerousCount: 0,
      errorCount: 0,
      timedOut: false,
    };
  }
  const resolvedRoot = path.resolve(folderPath.trim());
  const readLink =
    typeof opts.readShortcutLink === "function"
      ? opts.readShortcutLink
      : readShortcutLinkSafe;
  const checkExists = opts.checkExists !== false;
  const maxDepth = typeof opts.maxDepth === "number" ? opts.maxDepth : 4;
  const maxFiles = typeof opts.maxFiles === "number" && opts.maxFiles > 0 ? Math.floor(opts.maxFiles) : DEFAULT_MAX_SHORTCUTS;
  const chunkSize = typeof opts.chunkSize === "number" && opts.chunkSize > 0 ? Math.floor(opts.chunkSize) : DEFAULT_CHUNK_SIZE;
  const itemTimeoutMs = typeof opts.itemTimeoutMs === "number" && opts.itemTimeoutMs > 0 ? opts.itemTimeoutMs : DEFAULT_ITEM_TIMEOUT_MS;
  const totalTimeoutMs = typeof opts.totalTimeoutMs === "number" && opts.totalTimeoutMs > 0 ? opts.totalTimeoutMs : DEFAULT_TOTAL_TIMEOUT_MS;

  const deadlineMs = Date.now() + totalTimeoutMs;
  const { files, dirErrors } = await collectAppFilesAsync(resolvedRoot, maxDepth, maxFiles, deadlineMs);

  const byExePath = new Map();
  let scannedCount = 0;
  let skippedDangerousCount = 0;
  let errorCount = dirErrors;
  let timedOut = Date.now() >= deadlineMs;

  for (let i = 0; i < files.length; i += chunkSize) {
    if (Date.now() >= deadlineMs) {
      timedOut = true;
      break;
    }
    const chunk = files.slice(i, i + chunkSize);
    for (const filePath of chunk) {
      if (Date.now() >= deadlineMs) {
        timedOut = true;
        break;
      }
      scannedCount += 1;
      const lower = filePath.toLowerCase();
      let target = "";
      let displayName = "";
      let source = "folder_exe";
      let shortcutPath = "";

      if (lower.endsWith(".lnk")) {
        source = "folder_lnk";
        shortcutPath = filePath;
        displayName = cleanShortcutDisplayName(filePath);
        if (isFilteredShortcutName(displayName)) {
          continue;
        }
        try {
          const rawRes = readLink(filePath);
          const linkInfo =
            rawRes && typeof rawRes.then === "function"
              ? await withTimeout(rawRes, itemTimeoutMs, "shortcut parse timeout")
              : rawRes;
          target = linkInfo && typeof linkInfo.target === "string" ? linkInfo.target.trim() : "";
        } catch (_err) {
          errorCount += 1;
          continue;
        }
      } else if (lower.endsWith(".exe")) {
        target = filePath;
        displayName = cleanExeDisplayName(filePath);
        if (isFilteredShortcutName(displayName)) {
          continue;
        }
      } else {
        continue;
      }

      if (!target) {
        continue;
      }
      const rejectReason = classifyRejectedExe(target, { checkExists, filterAuxiliary: true });
      if (rejectReason) {
        if (rejectReason === "dangerous_exe") {
          skippedDangerousCount += 1;
        }
        continue;
      }
      const exeKey = normalizeExePath(target);
      if (!byExePath.has(exeKey)) {
        byExePath.set(exeKey, {
          name: displayName || cleanExeDisplayName(target),
          path: target,
          exeName: path.win32.basename(target),
          source,
          shortcutPath,
          icon: "",
        });
      }
    }
    await yieldToEventLoop();
  }

  const items = Array.from(byExePath.values()).sort((a, b) =>
    a.name.localeCompare(b.name, "zh-CN")
  );
  return {
    ok: true,
    folder: resolvedRoot,
    items,
    scannedCount,
    skippedDangerousCount,
    errorCount,
    timedOut,
  };
}

/**
 * 当 Windows 文件选择器自动解引用 .lnk 并直接返回目标 .exe 路径时，
 * 快速反查桌面/开始菜单中的快捷方式，还原用户看到的快捷方式名称（例如“夸克网盘”）。
 */
async function lookupShortcutNamesByExe(exeKeysSet, options) {
  const result = new Map();
  if (!exeKeysSet || exeKeysSet.size === 0) {
    return result;
  }
  const opts = options || {};
  const roots = Array.isArray(opts.shortcutRoots)
    ? opts.shortcutRoots
    : getDefaultScanRoots(opts.electronApp);
  const readLink =
    typeof opts.readShortcutLink === "function"
      ? opts.readShortcutLink
      : readShortcutLinkSafe;
  const deadlineMs = Date.now() + 2500;

  for (const root of roots) {
    if (Date.now() >= deadlineMs || result.size >= exeKeysSet.size) {
      break;
    }
    if (!root || !root.dir) {
      continue;
    }
    const { files } = await collectLnkFilesAsync(root.dir, 3, 400, deadlineMs);
    for (const lnkPath of files) {
      if (Date.now() >= deadlineMs || result.size >= exeKeysSet.size) {
        break;
      }
      const displayName = cleanShortcutDisplayName(lnkPath);
      if (!displayName || isFilteredShortcutName(displayName)) {
        continue;
      }
      try {
        const rawRes = readLink(lnkPath);
        const linkInfo = rawRes && typeof rawRes.then === "function" ? await rawRes : rawRes;
        const target = linkInfo && typeof linkInfo.target === "string" ? linkInfo.target.trim() : "";
        if (!target) {
          continue;
        }
        const key = normalizeExePath(target);
        if (exeKeysSet.has(key) && !result.has(key)) {
          result.set(key, { name: displayName, shortcutPath: lnkPath });
        }
      } catch (_err) {
        // ignore single broken shortcut
      }
    }
  }
  return result;
}

/**
 * 解析文件选择器选中的一个或多个 .exe / .lnk 文件，去重并拦截危险程序。
 * 若传入的是被 Windows 文件选择器自动解引用后的 .exe，且开启 resolveShortcutNames，
 * 会反查桌面/开始菜单快捷方式还原友好名称（如“夸克网盘”）。
 */
async function resolvePickedAppFiles(filePaths, options) {
  const opts = options || {};
  const list = Array.isArray(filePaths) ? filePaths : [];
  const readLink =
    typeof opts.readShortcutLink === "function"
      ? opts.readShortcutLink
      : readShortcutLinkSafe;
  const checkExists = opts.checkExists !== false;
  const resolveShortcutNames = Boolean(opts.resolveShortcutNames);

  const byExePath = new Map();
  const rejected = [];
  const exeKeysNeedingNameLookup = new Set();

  for (const rawPath of list) {
    if (typeof rawPath !== "string" || !rawPath.trim()) {
      continue;
    }
    const filePath = rawPath.trim();
    const lower = filePath.toLowerCase();
    let target = "";
    let displayName = "";
    let source = "picker_exe";
    let shortcutPath = "";

    if (lower.endsWith(".lnk")) {
      source = "picker_lnk";
      shortcutPath = filePath;
      displayName = cleanShortcutDisplayName(filePath);
      try {
        const rawRes = readLink(filePath);
        const linkInfo = rawRes && typeof rawRes.then === "function" ? await rawRes : rawRes;
        target = linkInfo && typeof linkInfo.target === "string" ? linkInfo.target.trim() : "";
      } catch (err) {
        rejected.push({ path: filePath, reason: "invalid_lnk", detail: err ? err.message : "" });
        continue;
      }
    } else if (lower.endsWith(".exe")) {
      target = filePath;
      displayName = cleanExeDisplayName(filePath);
    } else {
      rejected.push({ path: filePath, reason: "unsupported_extension" });
      continue;
    }

    if (!target) {
      rejected.push({ path: filePath, reason: "empty_target" });
      continue;
    }

    // 文件选择器由用户显式挑选：强制拦截危险程序与非法路径，不误伤用户手动选择的工具 exe
    const rejectReason = classifyRejectedExe(target, { checkExists, filterAuxiliary: false });
    if (rejectReason) {
      rejected.push({ path: target, reason: rejectReason });
      continue;
    }

    const exeKey = normalizeExePath(target);
    const prev = byExePath.get(exeKey);
    if (!prev || (prev.source !== "picker_lnk" && source === "picker_lnk")) {
      byExePath.set(exeKey, {
        name: displayName || cleanExeDisplayName(target),
        path: target,
        exeName: path.win32.basename(target),
        source,
        shortcutPath,
        icon: "",
      });
      if (source === "picker_exe" && resolveShortcutNames) {
        exeKeysNeedingNameLookup.add(exeKey);
      } else {
        exeKeysNeedingNameLookup.delete(exeKey);
      }
    }
  }

  if (resolveShortcutNames && exeKeysNeedingNameLookup.size > 0) {
    try {
      const matched = await lookupShortcutNamesByExe(exeKeysNeedingNameLookup, opts);
      for (const [exeKey, info] of matched.entries()) {
        const item = byExePath.get(exeKey);
        if (item && info && info.name) {
          item.name = info.name;
          item.shortcutPath = info.shortcutPath || item.shortcutPath;
          item.source = "picker_lnk_resolved";
        }
      }
    } catch (_err) {
      // 反查失败不影响正常添加
    }
  }

  return {
    ok: true,
    items: Array.from(byExePath.values()),
    rejected,
  };
}

module.exports = {
  DENY_EXE_NAMES,
  parseLnkBuffer,
  readShortcutLinkSafe,
  normalizeExePath,
  isSafeExeTarget,
  isFilteredShortcutName,
  cleanShortcutDisplayName,
  cleanExeDisplayName,
  getDefaultScanRoots,
  scanInstalledShortcuts,
  scanFolderForApps,
  resolvePickedAppFiles,
};
