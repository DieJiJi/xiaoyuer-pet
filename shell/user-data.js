"use strict";

const fs = require("fs");
const path = require("path");

const APP_DATA_FOLDER_NAME = "XiaoYuErPet";
const CONFIG_FILE_NAME = ["config", "json"].join(".");
const EXAMPLE_CONFIG_NAME = "config.example.json";
const SHELL_STATE_FILE_NAME = "pet-shell-state.json";

function isPlainObject(value) {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function deepMerge(base, override) {
  const out = isPlainObject(base) ? Object.assign({}, base) : {};
  if (!isPlainObject(override)) {
    return out;
  }
  for (const key of Object.keys(override)) {
    const val = override[key];
    if (isPlainObject(val) && isPlainObject(out[key])) {
      out[key] = deepMerge(out[key], val);
    } else if (Array.isArray(val)) {
      out[key] = val.slice();
    } else {
      out[key] = val;
    }
  }
  return out;
}

function isPlaceholder(value) {
  if (typeof value !== "string") {
    return false;
  }
  const v = value.trim();
  if (!v) {
    return true;
  }
  const upper = v.toUpperCase();
  return (v.startsWith("<") && v.endsWith(">")) || upper.includes("YOUR_") || upper.includes("CHANGE_ME");
}

/**
 * 解析用户数据目录：Windows 默认 %APPDATA%/XiaoYuErPet，支持 XIAOYUER_DATA_DIR 覆盖。
 */
function getUserDataDir(electronApp) {
  const envDir = process.env.XIAOYUER_DATA_DIR && process.env.XIAOYUER_DATA_DIR.trim();
  if (envDir) {
    return path.resolve(envDir);
  }
  if (electronApp && typeof electronApp.getPath === "function") {
    try {
      return path.join(electronApp.getPath("appData"), APP_DATA_FOLDER_NAME);
    } catch (_err) {
      // fallback below
    }
  }
  const appData = process.env.APPDATA || process.env.HOME || process.cwd();
  return path.join(appData, APP_DATA_FOLDER_NAME);
}

function getPaths(electronApp) {
  const userDataDir = getUserDataDir(electronApp);
  return {
    userDataDir,
    configPath: path.join(userDataDir, CONFIG_FILE_NAME),
    skillsDir: path.join(userDataDir, "skills"),
    motionsDir: path.join(userDataDir, "motions"),
    logsDir: path.join(userDataDir, "logs"),
    shellStatePath: path.join(userDataDir, SHELL_STATE_FILE_NAME),
  };
}

/**
 * 解析默认模板资源根目录（打包态取 process.resourcesPath/defaults，开发态取仓库根目录）。
 */
function getDefaultSources(electronApp) {
  const isPackaged = Boolean(electronApp && electronApp.isPackaged);
  if (isPackaged && process.resourcesPath) {
    const defaultsRoot = path.join(process.resourcesPath, "defaults");
    return {
      isPackaged: true,
      exampleConfigPath: path.join(defaultsRoot, EXAMPLE_CONFIG_NAME),
      skillsDir: path.join(defaultsRoot, "skills"),
      motionsDir: path.join(defaultsRoot, "motions"),
      backendDir: path.join(process.resourcesPath, "backend"),
      pythonExe: path.join(process.resourcesPath, "python-embed", "python.exe"),
    };
  }
  const repoRoot = path.resolve(__dirname, "..");
  return {
    isPackaged: false,
    exampleConfigPath: path.join(repoRoot, EXAMPLE_CONFIG_NAME),
    skillsDir: path.join(repoRoot, "skills"),
    motionsDir: path.join(__dirname, "web", "motions"),
    backendDir: repoRoot,
    pythonExe: process.env.XIAOYUER_PYTHON || "python",
  };
}

/**
 * 递归复制目录：仅在目标文件不存在时写入，绝不覆盖已有用户文件。
 */
function copyDirIfMissing(srcDir, dstDir, options) {
  const opts = options || {};
  const skipNames = new Set(opts.skipNames || ["__pycache__", ".DS_Store", "Thumbs.db"]);
  const skipExts = new Set((opts.skipExts || []).map((e) => e.toLowerCase()));
  const copied = [];

  if (!srcDir || !fs.existsSync(srcDir)) {
    return copied;
  }
  fs.mkdirSync(dstDir, { recursive: true });

  const entries = fs.readdirSync(srcDir, { withFileTypes: true });
  for (const entry of entries) {
    if (skipNames.has(entry.name)) {
      continue;
    }
    const srcPath = path.join(srcDir, entry.name);
    const dstPath = path.join(dstDir, entry.name);
    if (entry.isDirectory()) {
      copied.push(...copyDirIfMissing(srcPath, dstPath, opts));
    } else if (entry.isFile()) {
      const ext = path.extname(entry.name).toLowerCase();
      if (skipExts.has(ext)) {
        continue;
      }
      if (!fs.existsSync(dstPath)) {
        fs.mkdirSync(path.dirname(dstPath), { recursive: true });
        fs.copyFileSync(srcPath, dstPath);
        copied.push(dstPath);
      }
    }
  }
  return copied;
}

/**
 * 首次运行种子初始化（幂等）：
 * - 创建 %APPDATA%/XiaoYuErPet/{skills,motions,logs}
 * - 仅在用户配置文件不存在时从 config.example.json 生成默认配置
 * - 仅补充缺失的默认 skills / motions 模板文件，升级时绝不覆盖用户文件
 */
function seedUserData(electronApp, overrides) {
  const paths = (overrides && overrides.paths) || getPaths(electronApp);
  const sources = (overrides && overrides.sources) || getDefaultSources(electronApp);

  fs.mkdirSync(paths.userDataDir, { recursive: true });
  fs.mkdirSync(paths.skillsDir, { recursive: true });
  fs.mkdirSync(paths.motionsDir, { recursive: true });
  fs.mkdirSync(paths.logsDir, { recursive: true });

  let configCreated = false;
  if (!fs.existsSync(paths.configPath)) {
    let baseCfg = {};
    if (sources.exampleConfigPath && fs.existsSync(sources.exampleConfigPath)) {
      try {
        baseCfg = JSON.parse(fs.readFileSync(sources.exampleConfigPath, "utf8"));
      } catch (_err) {
        baseCfg = {};
      }
    }
    const seededCfg = deepMerge(baseCfg, {
      skills: {
        enabled: true,
        dir: paths.skillsDir,
      },
      gptsovits: {
        dir: "",
        start_script: "",
        api_url: (baseCfg.tts && baseCfg.tts.base_url) || "http://127.0.0.1:9880",
      },
    });
    fs.writeFileSync(paths.configPath, JSON.stringify(seededCfg, null, 2) + "\n", "utf8");
    configCreated = true;
  }

  const skillCopyOpts = {
    skipNames: ["__pycache__", ".DS_Store", "Thumbs.db"],
    skipExts: [".pyc", ".pyo"],
  };
  const copiedSkills = copyDirIfMissing(sources.skillsDir, paths.skillsDir, skillCopyOpts);
  // 兜底：若 defaults/skills 缺失或未包含某些技能，再从 backend/skills 补种（绝不覆盖已有文件）
  if (sources.backendDir) {
    const backendSkillsDir = path.join(sources.backendDir, "skills");
    if (
      backendSkillsDir !== sources.skillsDir &&
      fs.existsSync(backendSkillsDir)
    ) {
      copiedSkills.push(...copyDirIfMissing(backendSkillsDir, paths.skillsDir, skillCopyOpts));
    }
  }

  // 动作包模板种子复制：开发态也排除 .webm 以与打包态保持一致，绝不覆盖用户已有动作包
  const copiedMotions = copyDirIfMissing(sources.motionsDir, paths.motionsDir, {
    skipNames: ["__pycache__", ".DS_Store", "Thumbs.db"],
    skipExts: [".webm"],
  });

  return {
    paths,
    sources,
    configCreated,
    copiedSkills,
    copiedMotions,
  };
}

function readShellState(shellStatePath) {
  try {
    const raw = fs.readFileSync(shellStatePath, "utf8");
    const parsed = JSON.parse(raw);
    return isPlainObject(parsed) ? parsed : {};
  } catch (_err) {
    return {};
  }
}

function writeShellState(shellStatePath, patch) {
  const prev = readShellState(shellStatePath);
  const next = Object.assign({}, prev, isPlainObject(patch) ? patch : {});
  try {
    fs.mkdirSync(path.dirname(shellStatePath), { recursive: true });
    fs.writeFileSync(shellStatePath, JSON.stringify(next, null, 2) + "\n", "utf8");
  } catch (_err) {
    // 忽略只读环境写入失败
  }
  return next;
}

function atomicWriteJson(filePath, data) {
  const dir = path.dirname(filePath);
  fs.mkdirSync(dir, { recursive: true });
  const tmpPath = `${filePath}.tmp.${process.pid}.${Date.now()}`;
  const content = JSON.stringify(data, null, 2) + "\n";
  fs.writeFileSync(tmpPath, content, "utf8");
  try {
    fs.renameSync(tmpPath, filePath);
  } catch (err) {
    // Windows 下若并发读瞬间导致 renameSync 报 EPERM/EBUSY，安全回退为覆盖写入并清理临时文件
    if (err && (err.code === "EPERM" || err.code === "EBUSY" || err.code === "EACCES")) {
      fs.writeFileSync(filePath, content, "utf8");
      try {
        fs.unlinkSync(tmpPath);
      } catch (_unlinkErr) {
        // ignore
      }
      return;
    }
    try {
      fs.unlinkSync(tmpPath);
    } catch (_unlinkErr) {
      // ignore
    }
    throw err;
  }
}

function readUserConfig(configPath) {
  try {
    const raw = fs.readFileSync(configPath, "utf8");
    const parsed = JSON.parse(raw);
    return isPlainObject(parsed) ? parsed : {};
  } catch (_err) {
    return {};
  }
}

function writeUserConfig(configPath, patch) {
  const prev = readUserConfig(configPath);
  const next = deepMerge(prev, patch);
  atomicWriteJson(configPath, next);
  return next;
}

function _normalizeAppSpec(spec) {
  if (typeof spec === "string" && spec.trim()) {
    return { path: spec.trim(), args: [] };
  }
  if (isPlainObject(spec) && typeof spec.path === "string" && spec.path.trim()) {
    const args = Array.isArray(spec.args)
      ? spec.args.filter((a) => typeof a === "string")
      : [];
    const out = { path: spec.path.trim(), args };
    if (typeof spec.cwd === "string" && spec.cwd.trim()) {
      out.cwd = spec.cwd.trim();
    }
    return out;
  }
  return null;
}

function _serializeAppSpec(spec) {
  if (!spec || typeof spec.path !== "string" || !spec.path.trim()) {
    return null;
  }
  const args = Array.isArray(spec.args) ? spec.args.filter((a) => typeof a === "string") : [];
  if (args.length === 0 && !spec.cwd) {
    return spec.path.trim();
  }
  const out = { path: spec.path.trim(), args };
  if (typeof spec.cwd === "string" && spec.cwd.trim()) {
    out.cwd = spec.cwd.trim();
  }
  return out;
}

/**
 * 提取白名单设置（合并已启用 apps 与已禁用 disabled_apps，便于设置页统一管理）。
 */
function extractWhitelistSettings(cfg) {
  const wl = isPlainObject(cfg && cfg.whitelist) ? cfg.whitelist : {};
  const rawApps = isPlainObject(wl.apps) ? wl.apps : {};
  const rawDisabled = isPlainObject(wl.disabled_apps) ? wl.disabled_apps : {};
  const rawAliases = isPlainObject(wl.aliases) ? wl.aliases : {};
  const cooldownSec =
    typeof wl.cooldown_sec === "number" && Number.isFinite(wl.cooldown_sec) && wl.cooldown_sec >= 0
      ? wl.cooldown_sec
      : 3.0;

  const entries = [];
  const seenNames = new Set();

  for (const name of Object.keys(rawApps)) {
    const spec = _normalizeAppSpec(rawApps[name]);
    if (!spec || isPlaceholder(name) || isPlaceholder(spec.path)) {
      continue;
    }
    seenNames.add(name);
    entries.push({
      name,
      path: spec.path,
      args: spec.args,
      cwd: spec.cwd || "",
      enabled: true,
    });
  }
  for (const name of Object.keys(rawDisabled)) {
    if (seenNames.has(name)) {
      continue;
    }
    const spec = _normalizeAppSpec(rawDisabled[name]);
    if (!spec || isPlaceholder(name) || isPlaceholder(spec.path)) {
      continue;
    }
    seenNames.add(name);
    entries.push({
      name,
      path: spec.path,
      args: spec.args,
      cwd: spec.cwd || "",
      enabled: false,
    });
  }

  const aliases = {};
  for (const aliasKey of Object.keys(rawAliases)) {
    const target = rawAliases[aliasKey];
    if (typeof target === "string" && target.trim() && seenNames.has(target.trim())) {
      aliases[aliasKey] = target.trim();
    }
  }

  return {
    entries,
    aliases,
    cooldownSec,
  };
}

/**
 * 原子替换 config.json 中的 whitelist 节点（不经由 deepMerge 递归合并，彻底杜绝删除/禁用条目残留）。
 * payload 支持：
 *   { entries: [{ name, path, args?, cwd?, enabled? }], aliases?: {...}, cooldownSec?: number }
 */
function saveWhitelistConfig(configPath, payload) {
  const prev = readUserConfig(configPath);
  const prevWl = isPlainObject(prev.whitelist) ? prev.whitelist : {};
  const data = isPlainObject(payload) ? payload : {};

  const apps = {};
  const disabledApps = {};
  const validNames = new Set();

  const rawEntries = Array.isArray(data.entries) ? data.entries : [];
  for (const item of rawEntries) {
    if (!isPlainObject(item)) {
      continue;
    }
    const name = typeof item.name === "string" ? item.name.trim() : "";
    const serialized = _serializeAppSpec(item);
    if (!name || !serialized || isPlaceholder(name) || isPlaceholder(item.path)) {
      continue;
    }
    validNames.add(name);
    if (item.enabled === false) {
      disabledApps[name] = serialized;
    } else {
      apps[name] = serialized;
    }
  }

  const rawAliases = isPlainObject(data.aliases)
    ? data.aliases
    : isPlainObject(prevWl.aliases)
      ? prevWl.aliases
      : {};
  const aliases = {};
  for (const aliasKey of Object.keys(rawAliases)) {
    const k = aliasKey.trim();
    const target = typeof rawAliases[aliasKey] === "string" ? rawAliases[aliasKey].trim() : "";
    if (k && target && Object.prototype.hasOwnProperty.call(apps, target)) {
      aliases[k] = target;
    }
  }

  const cooldownSec =
    typeof data.cooldownSec === "number" && Number.isFinite(data.cooldownSec) && data.cooldownSec >= 0
      ? data.cooldownSec
      : typeof prevWl.cooldown_sec === "number" && Number.isFinite(prevWl.cooldown_sec)
        ? prevWl.cooldown_sec
        : 3.0;

  const nextWhitelist = {
    cooldown_sec: cooldownSec,
    apps,
    aliases,
  };
  if (Object.keys(disabledApps).length > 0) {
    nextWhitelist.disabled_apps = disabledApps;
  }

  // 整块替换 whitelist 节点，不走 deepMerge，确保已删除条目彻底消失
  const next = Object.assign({}, prev, { whitelist: nextWhitelist });
  atomicWriteJson(configPath, next);
  return next;
}

function normalizeServiceMode(mode) {
  if (typeof mode !== "string") {
    return "local";
  }
  const val = mode.trim().toLowerCase();
  if (val === "cloud" || val === "deepseek") {
    return val;
  }
  return "local";
}

function resolveServiceMode(cfg) {
  const root = isPlainObject(cfg) ? cfg : {};
  const bridge = isPlainObject(root.bridge) ? root.bridge : {};
  const rawMode = typeof root.mode === "string" ? root.mode.trim().toLowerCase() : "";
  if (rawMode === "deepseek") {
    return "deepseek";
  }
  if (rawMode === "local" || bridge.enabled === false) {
    return "local";
  }
  if (rawMode === "cloud") {
    return "cloud";
  }
  return "local";
}

function saveServiceMode(configPath, mode) {
  const nextMode = normalizeServiceMode(mode);
  return writeUserConfig(configPath, {
    mode: nextMode,
    bridge: {
      enabled: nextMode === "cloud",
    },
  });
}

function extractWizardSettings(cfg, shellState) {
  const bridge = isPlainObject(cfg.bridge) ? cfg.bridge : {};
  const deepseek = isPlainObject(cfg.deepseek) ? cfg.deepseek : {};
  const asr = isPlainObject(cfg.asr) ? cfg.asr : {};
  const provider = typeof asr.provider === "string" && asr.provider.trim() ? asr.provider.trim() : "openai_compatible";
  const openaiCfg = isPlainObject(asr.openai_compatible) ? asr.openai_compatible : {};
  const dashCfg = isPlainObject(asr.dashscope) ? asr.dashscope : {};
  const tts = isPlainObject(cfg.tts) ? cfg.tts : {};
  const sidecar = isPlainObject(cfg.gptsovits) ? cfg.gptsovits : {};
  const mode = resolveServiceMode(cfg);

  const cleanVal = (v) => (typeof v === "string" && !isPlaceholder(v) ? v.trim() : "");

  return {
    mode,
    bridgeEnabled: mode === "cloud",
    bridgeUrl: cleanVal(bridge.url),
    bridgeToken: cleanVal(bridge.token),
    deepseekBaseUrl: cleanVal(deepseek.base_url) || "https://api.deepseek.com/v1",
    deepseekApiKey: cleanVal(deepseek.api_key),
    deepseekModel: cleanVal(deepseek.model) || "deepseek-chat",
    deepseekPersonaPrompt:
      typeof deepseek.persona_prompt === "string" && !isPlaceholder(deepseek.persona_prompt)
        ? deepseek.persona_prompt.trim()
        : "你是小鱼儿，主人贴心又活泼的桌面宠物助手。回复自然简短，适合语音朗读。",
    asrProvider: provider,
    asrApiKey:
      provider === "dashscope" ? cleanVal(dashCfg.api_key) : cleanVal(openaiCfg.api_key),
    asrBaseUrl: cleanVal(openaiCfg.base_url) || "https://api.siliconflow.cn/v1",
    ttsBaseUrl: cleanVal(tts.base_url) || cleanVal(sidecar.api_url) || "http://127.0.0.1:9880",
    gptSovitsDir: typeof sidecar.dir === "string" ? sidecar.dir.trim() : "",
    gptSovitsStartScript: typeof sidecar.start_script === "string" ? sidecar.start_script.trim() : "",
    autoStart: Boolean(shellState && shellState.autoStart),
    scale:
      shellState && typeof shellState.scale === "number" && Number.isFinite(shellState.scale)
        ? shellState.scale
        : 1.0,
  };
}

function applyWizardSettings(configPath, input) {
  const data = isPlainObject(input) ? input : {};
  const provider =
    typeof data.asrProvider === "string" && data.asrProvider.trim()
      ? data.asrProvider.trim()
      : "openai_compatible";

  const patch = {
    bridge: {},
    deepseek: {},
    asr: { provider },
    tts: {},
    gptsovits: {},
  };

  if (typeof data.mode === "string" && data.mode.trim()) {
    const nextMode = normalizeServiceMode(data.mode);
    patch.mode = nextMode;
    patch.bridge.enabled = nextMode === "cloud";
  }

  if (typeof data.bridgeUrl === "string" && data.bridgeUrl.trim()) {
    patch.bridge.url = data.bridgeUrl.trim();
  }
  if (typeof data.bridgeToken === "string" && data.bridgeToken.trim()) {
    patch.bridge.token = data.bridgeToken.trim();
  }
  if (typeof data.deepseekBaseUrl === "string" && data.deepseekBaseUrl.trim()) {
    patch.deepseek.base_url = data.deepseekBaseUrl.trim();
  }
  if (typeof data.deepseekApiKey === "string" && data.deepseekApiKey.trim()) {
    patch.deepseek.api_key = data.deepseekApiKey.trim();
  }
  if (typeof data.deepseekModel === "string" && data.deepseekModel.trim()) {
    patch.deepseek.model = data.deepseekModel.trim();
  }
  if (typeof data.deepseekPersonaPrompt === "string") {
    patch.deepseek.persona_prompt = data.deepseekPersonaPrompt.trim();
  }
  if (typeof data.asrApiKey === "string" && data.asrApiKey.trim()) {
    if (provider === "dashscope") {
      patch.asr.dashscope = { api_key: data.asrApiKey.trim() };
    } else if (provider === "openai_compatible") {
      patch.asr.openai_compatible = { api_key: data.asrApiKey.trim() };
    }
  }
  if (typeof data.asrBaseUrl === "string" && data.asrBaseUrl.trim() && provider === "openai_compatible") {
    patch.asr.openai_compatible = Object.assign({}, patch.asr.openai_compatible, {
      base_url: data.asrBaseUrl.trim(),
    });
  }
  if (typeof data.ttsBaseUrl === "string" && data.ttsBaseUrl.trim()) {
    patch.tts.base_url = data.ttsBaseUrl.trim();
    patch.gptsovits.api_url = data.ttsBaseUrl.trim();
  }
  if (typeof data.gptSovitsDir === "string") {
    patch.gptsovits.dir = data.gptSovitsDir.trim();
  }
  if (typeof data.gptSovitsStartScript === "string") {
    patch.gptsovits.start_script = data.gptSovitsStartScript.trim();
  }

  let nextCfg = writeUserConfig(configPath, patch);
  if (isPlainObject(data.whitelist)) {
    nextCfg = saveWhitelistConfig(configPath, data.whitelist);
  }
  return nextCfg;
}

/**
 * 判断是否需要弹出首次运行向导：
 * 当 bridge.url / bridge.token / deepseek.api_key / ASR key 仍为占位符或为空，且用户未显式跳过时返回 true。
 */
function needsFirstRunSetup(cfg, shellState) {
  if (shellState && shellState.setupDismissed) {
    return false;
  }
  const mode = resolveServiceMode(cfg);
  const bridge = isPlainObject(cfg && cfg.bridge) ? cfg.bridge : {};
  const deepseek = isPlainObject(cfg && cfg.deepseek) ? cfg.deepseek : {};
  const asr = isPlainObject(cfg && cfg.asr) ? cfg.asr : {};
  const provider = typeof asr.provider === "string" ? asr.provider.trim() : "openai_compatible";

  if (mode === "cloud" && (isPlaceholder(bridge.url) || isPlaceholder(bridge.token))) {
    return true;
  }
  if (mode === "deepseek" && isPlaceholder(deepseek.api_key)) {
    return true;
  }
  if (provider === "openai_compatible") {
    const oai = isPlainObject(asr.openai_compatible) ? asr.openai_compatible : {};
    if (isPlaceholder(oai.api_key)) {
      return true;
    }
  } else if (provider === "dashscope") {
    const ds = isPlainObject(asr.dashscope) ? asr.dashscope : {};
    if (isPlaceholder(ds.api_key)) {
      return true;
    }
  }
  return false;
}

module.exports = {
  APP_DATA_FOLDER_NAME,
  CONFIG_FILE_NAME,
  EXAMPLE_CONFIG_NAME,
  SHELL_STATE_FILE_NAME,
  deepMerge,
  isPlaceholder,
  normalizeServiceMode,
  resolveServiceMode,
  saveServiceMode,
  getUserDataDir,
  getPaths,
  getDefaultSources,
  copyDirIfMissing,
  seedUserData,
  readShellState,
  writeShellState,
  readUserConfig,
  writeUserConfig,
  atomicWriteJson,
  extractWhitelistSettings,
  saveWhitelistConfig,
  extractWizardSettings,
  applyWizardSettings,
  needsFirstRunSetup,
};
