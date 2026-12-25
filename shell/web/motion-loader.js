/**
 * motion-loader.js
 * 小鱼儿桌宠 2D 透明 WebM 动作包加载与校验器。
 *
 * 特点：
 * - 零 Electron API、零远程 URL；严格拦截路径穿越与非本地协议。
 * - 加载 motions/<pack>/manifest.json 并规范化片段元数据。
 * - 任意加载异常（404、JSON 损坏、空列表）均返回安全回退结果，由渲染器无缝回退到 PNG 情绪立绘。
 */
(function (root) {
  "use strict";

  const SUPPORTED_STATES = [
    "idle",
    "listening",
    "thinking",
    "speaking",
    "happy",
    "sad",
    "sleepy",
    "excited",
    "calm",
    "shy",
  ];

  const SUPPORTED_EMOTIONS = ["calm", "happy", "excited", "sleepy", "sad", "shy"];
  const SUPPORTED_TRIGGERS = ["click", "drag"];

  const DEFAULT_PACK_ID = "sample";
  const DEFAULT_BASE_DIR = "./motions";
  const DEFAULT_CROSSFADE_MS = 220;
  const DEFAULT_COOLDOWN_MS = 4000;
  const DEFAULT_DURATION_MS = 3000;

  const PACK_ID_PATTERN = /^[A-Za-z0-9_-]{1,64}$/;
  const SCHEME_PATTERN = /^[a-z][a-z0-9+.-]*:/i;

  function isValidPackId(packId) {
    return typeof packId === "string" && PACK_ID_PATTERN.test(packId.trim());
  }

  function sanitizePackId(packId) {
    if (isValidPackId(packId)) {
      return packId.trim();
    }
    return DEFAULT_PACK_ID;
  }

  /**
   * 仅允许动作包目录内的安全相对 .webm 路径，禁止绝对路径、协议头、反斜杠与 .. 穿越。
   */
  function isSafeClipFile(filePath) {
    if (typeof filePath !== "string") {
      return false;
    }
    const trimmed = filePath.trim();
    if (!trimmed || trimmed.length > 260) {
      return false;
    }
    if (trimmed.startsWith("/") || trimmed.startsWith("\\") || trimmed.includes("\\")) {
      return false;
    }
    if (SCHEME_PATTERN.test(trimmed)) {
      return false;
    }
    if (!trimmed.toLowerCase().endsWith(".webm")) {
      return false;
    }
    const parts = trimmed.split("/");
    for (let i = 0; i < parts.length; i += 1) {
      const seg = parts[i];
      if (!seg || seg === "." || seg === "..") {
        return false;
      }
    }
    return true;
  }

  function normalizeStringList(value, allowSet) {
    if (!Array.isArray(value)) {
      return [];
    }
    const seen = Object.create(null);
    const out = [];
    for (let i = 0; i < value.length; i += 1) {
      if (typeof value[i] !== "string") {
        continue;
      }
      const key = value[i].trim().toLowerCase();
      if (!key || seen[key]) {
        continue;
      }
      if (allowSet && allowSet.indexOf(key) === -1) {
        continue;
      }
      seen[key] = true;
      out.push(key);
    }
    return out;
  }

  function normalizeNumber(value, fallback, min, max) {
    const num = Number(value);
    if (!Number.isFinite(num)) {
      return fallback;
    }
    return Math.max(min, Math.min(max, num));
  }

  function normalizeClip(raw, index, packBaseUrl, defaultCooldownMs) {
    if (!raw || typeof raw !== "object") {
      return null;
    }
    if (!isSafeClipFile(raw.file)) {
      return null;
    }

    const rawState = typeof raw.state === "string" ? raw.state.trim().toLowerCase() : "";
    const rawCategory = typeof raw.category === "string" ? raw.category.trim().toLowerCase() : "";
    const state =
      SUPPORTED_STATES.indexOf(rawState) !== -1
        ? rawState
        : SUPPORTED_STATES.indexOf(rawCategory) !== -1
          ? rawCategory
          : "idle";
    const category = rawCategory || state;

    const id =
      typeof raw.id === "string" && raw.id.trim()
        ? raw.id.trim()
        : `${state}_clip_${index + 1}`;
    const file = raw.file.trim();
    const emotions = normalizeStringList(raw.emotions, SUPPORTED_EMOTIONS);
    const triggers = normalizeStringList(raw.triggers, SUPPORTED_TRIGGERS);
    const loop = Boolean(raw.loop);
    const weight = normalizeNumber(raw.weight, 1, 0.01, 1000);
    const durationMs = Math.round(
      normalizeNumber(raw.duration_ms !== undefined ? raw.duration_ms : raw.duration, DEFAULT_DURATION_MS, 200, 60000)
    );
    const cooldownMs = Math.round(
      normalizeNumber(raw.cooldown_ms !== undefined ? raw.cooldown_ms : raw.cooldown, defaultCooldownMs, 0, 300000)
    );

    const cleanBase = String(packBaseUrl || "").replace(/\/+$/, "");
    const url = cleanBase ? `${cleanBase}/${file}` : file;
    const label = typeof raw.label === "string" && raw.label.trim() ? raw.label.trim() : "";

    return {
      id,
      file,
      url,
      category,
      state,
      emotions,
      triggers,
      loop,
      weight,
      durationMs,
      cooldownMs,
      ...(label ? { label } : {}),
    };
  }

  function createEmptyPack(packId, reason) {
    return {
      ok: false,
      fallback: "png",
      reason: reason || "empty_pack",
      schemaVersion: 1,
      packId: sanitizePackId(packId),
      name: "",
      version: "0.0.0",
      defaultCrossfadeMs: DEFAULT_CROSSFADE_MS,
      defaultCooldownMs: DEFAULT_COOLDOWN_MS,
      idleRotateMs: 0,
      clips: [],
    };
  }

  function normalizeManifest(raw, packId, baseDir) {
    const safePackId = sanitizePackId(packId);
    if (!raw || typeof raw !== "object") {
      return createEmptyPack(safePackId, "invalid_manifest");
    }
    const cleanBaseDir = String(baseDir || DEFAULT_BASE_DIR).replace(/\/+$/, "");
    const customBase =
      typeof raw._baseUrl === "string" &&
      (raw._baseUrl.startsWith("file://") || raw._baseUrl.startsWith("./"))
        ? raw._baseUrl.replace(/\/+$/, "")
        : "";
    const packBaseUrl = customBase || `${cleanBaseDir}/${safePackId}`;

    const defaultCrossfadeMs = Math.round(
      normalizeNumber(raw.default_crossfade_ms, DEFAULT_CROSSFADE_MS, 0, 2000)
    );
    const defaultCooldownMs = Math.round(
      normalizeNumber(raw.default_cooldown_ms, DEFAULT_COOLDOWN_MS, 0, 300000)
    );
    const idleRotateMs = Math.round(
      normalizeNumber(raw.idle_rotate_ms, 0, 0, 300000)
    );

    const rawClips = Array.isArray(raw.clips) ? raw.clips : [];
    const clips = [];
    const seenIds = Object.create(null);
    for (let i = 0; i < rawClips.length; i += 1) {
      const normalized = normalizeClip(rawClips[i], i, packBaseUrl, defaultCooldownMs);
      if (!normalized) {
        continue;
      }
      if (seenIds[normalized.id]) {
        continue;
      }
      seenIds[normalized.id] = true;
      clips.push(normalized);
    }

    return {
      ok: clips.length > 0,
      fallback: clips.length > 0 ? "webm" : "png",
      reason: clips.length > 0 ? "loaded" : "no_valid_clips",
      schemaVersion: Math.round(normalizeNumber(raw.schema_version, 1, 1, 99)),
      packId: isValidPackId(raw.pack_id) ? raw.pack_id.trim() : safePackId,
      name: typeof raw.name === "string" ? raw.name : safePackId,
      version: typeof raw.version === "string" ? raw.version : "0.1.0",
      defaultCrossfadeMs,
      defaultCooldownMs,
      idleRotateMs,
      clips,
    };
  }

  function resolveRequestedPackId() {
    try {
      if (root && root.location && typeof root.location.search === "string") {
        const params = new URLSearchParams(root.location.search);
        const requested = params.get("motion_pack");
        if (requested && isValidPackId(requested)) {
          return requested.trim();
        }
      }
    } catch (_err) {
      // ignore
    }
    return DEFAULT_PACK_ID;
  }

  async function loadMotionPack(packId, options) {
    const opts = options || {};
    const safePackId = sanitizePackId(packId || resolveRequestedPackId());
    const baseDir = String(opts.baseDir || DEFAULT_BASE_DIR).replace(/\/+$/, "");
    const manifestUrl = `${baseDir}/${safePackId}/manifest.json`;

    // 优先使用外部注入的 fetcher（测试环境）；否则在 Electron 宿主下走安全 IPC 读取，避免 file:// fetch 受限
    if (typeof opts.fetcher !== "function") {
      const host = opts.host || (root && root.petHost);
      if (host && typeof host.loadMotionManifest === "function") {
        try {
          const data = await host.loadMotionManifest(safePackId);
          if (data && typeof data === "object") {
            return normalizeManifest(data, safePackId, baseDir);
          }
        } catch (_err) {
          // IPC 失败时继续尝试 fetch 回退
        }
      }
    }

    const fetcher = typeof opts.fetcher === "function" ? opts.fetcher : root.fetch;
    if (typeof fetcher !== "function") {
      return createEmptyPack(safePackId, "fetch_unavailable");
    }

    try {
      const resp = await fetcher(manifestUrl, { cache: "no-cache" });
      if (!resp || !resp.ok) {
        return createEmptyPack(safePackId, `http_${resp ? resp.status : "error"}`);
      }
      const data = await resp.json();
      return normalizeManifest(data, safePackId, baseDir);
    } catch (_err) {
      return createEmptyPack(safePackId, "manifest_load_failed");
    }
  }

  const api = {
    SUPPORTED_STATES,
    SUPPORTED_EMOTIONS,
    SUPPORTED_TRIGGERS,
    DEFAULT_PACK_ID,
    DEFAULT_BASE_DIR,
    DEFAULT_CROSSFADE_MS,
    DEFAULT_COOLDOWN_MS,
    isValidPackId,
    sanitizePackId,
    isSafeClipFile,
    normalizeManifest,
    createEmptyPack,
    resolveRequestedPackId,
    loadMotionPack,
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  if (root) {
    root.PetMotionLoader = api;
  }
})(typeof window !== "undefined" ? window : globalThis);
