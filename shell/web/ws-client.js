/**
 * ws-client.js
 * 小鱼儿桌宠壳 <-> 本地语音服务（包2）WebSocket 客户端。
 *
 * 特点：
 * - 零外部依赖、零 Electron API。
 * - 安全边界：仅允许连接本机（127.0.0.1 / localhost / ::1）或局域网/组网私有 IP，拒绝连接公网远程服务器。
 * - 优雅降级：本地语音服务未启动或中途退出时，自动切换为离线状态并以指数退避（1s -> 8s）重连。
 */
(function (global) {
  "use strict";

  const DEFAULT_WS_PORT = 18766;
  const STORAGE_KEY = "xiaoyuer_pet_local_ws_url";
  const MIN_RETRY_MS = 1000;
  const MAX_RETRY_MS = 8000;
  const PING_INTERVAL_MS = 15000;

  /**
   * 校验主机名是否属于本机或局域网/内网（RFC1918 / Tailscale CGNAT / .local），严禁连接公网远程地址。
   */
  function isLocalOrLanHost(hostname) {
    if (typeof hostname !== "string" || !hostname) {
      return false;
    }
    const host = hostname.trim().toLowerCase().replace(/^\[|\]$/g, "");
    if (host === "127.0.0.1" || host === "localhost" || host === "::1" || host.endsWith(".local")) {
      return true;
    }
    const ipv4 = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/.exec(host);
    if (!ipv4) {
      return false;
    }
    const octets = [Number(ipv4[1]), Number(ipv4[2]), Number(ipv4[3]), Number(ipv4[4])];
    if (octets.some((n) => n < 0 || n > 255)) {
      return false;
    }
    const [a, b] = octets;
    if (a === 127 || a === 10) {
      return true;
    }
    if (a === 192 && b === 168) {
      return true;
    }
    if (a === 172 && b >= 16 && b <= 31) {
      return true;
    }
    // Tailscale / WireGuard 常见 CGNAT 内网网段 100.64.0.0/10
    if (a === 100 && b >= 64 && b <= 127) {
      return true;
    }
    return false;
  }

  function validateLocalWsUrl(rawUrl) {
    if (typeof rawUrl !== "string" || !rawUrl.trim()) {
      return { ok: false, reason: "请输入 WebSocket 地址" };
    }
    let parsed;
    try {
      parsed = new URL(rawUrl.trim());
    } catch (_err) {
      return { ok: false, reason: "地址格式无效（示例：ws://127.0.0.1:18766）" };
    }
    if (parsed.protocol !== "ws:" && parsed.protocol !== "wss:") {
      return { ok: false, reason: "协议必须为 ws:// 或 wss://" };
    }
    if (!isLocalOrLanHost(parsed.hostname)) {
      return { ok: false, reason: "仅允许连接本机或同一局域网/内网地址" };
    }
    return { ok: true, url: parsed.toString().replace(/\/$/, "") };
  }

  function resolveDefaultWsUrl() {
    const params = new URLSearchParams(global.location.search || "");
    const queryWs = params.get("ws");
    if (queryWs) {
      const check = validateLocalWsUrl(queryWs);
      if (check.ok) {
        return check.url;
      }
    }

    try {
      const saved = global.localStorage && global.localStorage.getItem(STORAGE_KEY);
      if (saved) {
        const check = validateLocalWsUrl(saved);
        if (check.ok) {
          return check.url;
        }
      }
    } catch (_err) {
      // 忽略无痕/受限存储异常
    }

    const queryPort = Number(params.get("port")) || DEFAULT_WS_PORT;
    const proto = global.location.protocol;
    const host = global.location.hostname;
    if ((proto === "http:" || proto === "https:") && isLocalOrLanHost(host)) {
      const wsProto = proto === "https:" ? "wss:" : "ws:";
      return `${wsProto}//${host}:${queryPort}`;
    }
    return `ws://127.0.0.1:${queryPort}`;
  }

  function createVoiceSocketClient(handlers) {
    const cb = handlers || {};
    let wsUrl = resolveDefaultWsUrl();
    let ws = null;
    let retryAttempt = 0;
    let retryTimer = null;
    let pingTimer = null;
    let disposed = false;
    let connected = false;

    function clearTimers() {
      if (retryTimer !== null) {
        clearTimeout(retryTimer);
        retryTimer = null;
      }
      if (pingTimer !== null) {
        clearInterval(pingTimer);
        pingTimer = null;
      }
    }

    function scheduleReconnect() {
      if (disposed || retryTimer !== null) {
        return;
      }
      const base = Math.min(MAX_RETRY_MS, MIN_RETRY_MS * Math.pow(2, retryAttempt));
      const delay = Math.round(base + Math.random() * 250);
      retryAttempt = Math.min(retryAttempt + 1, 6);
      if (typeof cb.onOffline === "function") {
        cb.onOffline({ retryInMs: delay, url: wsUrl });
      }
      retryTimer = setTimeout(() => {
        retryTimer = null;
        connect();
      }, delay);
    }

    function handleMessage(rawData) {
      if (typeof rawData !== "string") {
        return;
      }
      let msg;
      try {
        msg = JSON.parse(rawData);
      } catch (_err) {
        return;
      }
      if (!msg || typeof msg !== "object") {
        return;
      }

      switch (msg.type) {
        case "hello":
          if (typeof cb.onEmotion === "function" && msg.emotion) {
            cb.onEmotion(msg.emotion);
          }
          if (typeof cb.onState === "function" && msg.state) {
            cb.onState(msg.state);
          }
          if (typeof cb.onLevel === "function" && typeof msg.level === "number") {
            cb.onLevel(msg.level);
          }
          if (typeof cb.onMicPaused === "function" && typeof msg.mic_paused === "boolean") {
            cb.onMicPaused(msg.mic_paused);
          }
          if (typeof cb.onMode === "function" && typeof msg.mode === "string") {
            cb.onMode(msg.mode);
          }
          if (typeof cb.onSkills === "function" && Array.isArray(msg.skills)) {
            cb.onSkills(msg.skills);
          }
          break;
        case "state":
          if (typeof cb.onState === "function") {
            cb.onState(msg.state);
          }
          break;
        case "emotion":
          if (typeof cb.onEmotion === "function") {
            cb.onEmotion(msg.emotion);
          }
          break;
        case "level":
          if (typeof cb.onLevel === "function") {
            cb.onLevel(msg.level);
          }
          break;
        case "mic":
          if (typeof cb.onMicPaused === "function" && typeof msg.paused === "boolean") {
            cb.onMicPaused(msg.paused);
          }
          break;
        case "mode":
          if (typeof cb.onMode === "function" && typeof msg.mode === "string") {
            cb.onMode(msg.mode);
          }
          break;
        case "bubble":
          if (typeof cb.onBubble === "function") {
            cb.onBubble(msg);
          }
          break;
        case "skills":
          if (typeof cb.onSkills === "function" && Array.isArray(msg.skills)) {
            cb.onSkills(msg.skills);
          }
          break;
        case "motion":
          if (typeof cb.onMotion === "function") {
            cb.onMotion({ clipId: msg.clip_id || null, state: msg.state || null });
          }
          break;
        case "skill_confirm_request":
          if (typeof cb.onSkillConfirmRequest === "function") {
            cb.onSkillConfirmRequest(msg);
          }
          break;
        case "skill_confirm_closed":
          if (typeof cb.onSkillConfirmClosed === "function") {
            cb.onSkillConfirmClosed(msg);
          }
          break;
        case "skill_result":
          if (typeof cb.onSkillResult === "function") {
            cb.onSkillResult(msg);
          }
          break;
        case "speech_stopped":
          if (typeof cb.onSpeechStopped === "function") {
            cb.onSpeechStopped(msg);
          }
          break;
        default:
          break;
      }
    }

    function closeCurrentSocket() {
      if (ws) {
        ws.onopen = null;
        ws.onmessage = null;
        ws.onerror = null;
        ws.onclose = null;
        try {
          ws.close();
        } catch (_err) {
          // ignore
        }
        ws = null;
      }
    }

    function connect() {
      if (disposed) {
        return;
      }
      clearTimers();
      closeCurrentSocket();

      const check = validateLocalWsUrl(wsUrl);
      if (!check.ok) {
        connected = false;
        if (typeof cb.onOffline === "function") {
          cb.onOffline({ retryInMs: null, url: wsUrl, error: check.reason });
        }
        return;
      }

      try {
        ws = new WebSocket(check.url);
      } catch (_err) {
        connected = false;
        scheduleReconnect();
        return;
      }

      ws.onopen = () => {
        connected = true;
        retryAttempt = 0;
        if (typeof cb.onOnline === "function") {
          cb.onOnline({ url: check.url });
        }
        pingTimer = setInterval(() => {
          if (ws && ws.readyState === WebSocket.OPEN) {
            try {
              ws.send(JSON.stringify({ type: "ping" }));
            } catch (_err) {
              // ignore
            }
          }
        }, PING_INTERVAL_MS);
      };

      ws.onmessage = (event) => {
        handleMessage(event.data);
      };

      ws.onerror = () => {
        // 交由 onclose 统一触发离线降级与重连，避免重复回调
      };

      ws.onclose = () => {
        connected = false;
        clearTimers();
        ws = null;
        scheduleReconnect();
      };
    }

    return {
      start() {
        disposed = false;
        connect();
      },

      reconnectNow() {
        if (disposed) {
          return;
        }
        retryAttempt = 0;
        connect();
      },

      getUrl() {
        return wsUrl;
      },

      setCustomUrl(nextUrl) {
        const check = validateLocalWsUrl(nextUrl);
        if (!check.ok) {
          return check;
        }
        wsUrl = check.url;
        try {
          if (global.localStorage) {
            global.localStorage.setItem(STORAGE_KEY, wsUrl);
          }
        } catch (_err) {
          // ignore
        }
        retryAttempt = 0;
        connect();
        return { ok: true, url: wsUrl };
      },

      resetDefaultUrl() {
        try {
          if (global.localStorage) {
            global.localStorage.removeItem(STORAGE_KEY);
          }
        } catch (_err) {
          // ignore
        }
        wsUrl = resolveDefaultWsUrl();
        retryAttempt = 0;
        connect();
        return wsUrl;
      },

      isConnected() {
        return connected;
      },

      setMicPaused(paused) {
        if (!ws || ws.readyState !== WebSocket.OPEN) {
          return false;
        }
        try {
          ws.send(JSON.stringify({ type: "mic", paused: Boolean(paused) }));
          return true;
        } catch (_err) {
          return false;
        }
      },

      setMode(mode) {
        if (!ws || ws.readyState !== WebSocket.OPEN) {
          return false;
        }
        try {
          const next = mode === "cloud" || mode === "deepseek" ? mode : "local";
          ws.send(JSON.stringify({ type: "mode", mode: next }));
          return true;
        } catch (_err) {
          return false;
        }
      },

      runSkill(skillId, args) {
        if (!ws || ws.readyState !== WebSocket.OPEN || typeof skillId !== "string" || !skillId.trim()) {
          return false;
        }
        try {
          ws.send(
            JSON.stringify({
              type: "skill_run",
              skill_id: skillId.trim(),
              args: args && typeof args === "object" ? args : {},
            })
          );
          return true;
        } catch (_err) {
          return false;
        }
      },

      stopSpeech(source) {
        if (!ws || ws.readyState !== WebSocket.OPEN) {
          return false;
        }
        try {
          ws.send(
            JSON.stringify({
              type: "stop_speech",
              source: typeof source === "string" && source.trim() ? source.trim() : "ui",
            })
          );
          return true;
        } catch (_err) {
          return false;
        }
      },

      sendSkillConfirmReply(callId, nonce, approved, remember) {
        if (!ws || ws.readyState !== WebSocket.OPEN) {
          return false;
        }
        try {
          ws.send(
            JSON.stringify({
              type: "skill_confirm_reply",
              call_id: String(callId || ""),
              nonce: String(nonce || ""),
              approved: Boolean(approved),
              remember: Boolean(approved && remember),
            })
          );
          return true;
        } catch (_err) {
          return false;
        }
      },

      stop() {
        disposed = true;
        connected = false;
        clearTimers();
        closeCurrentSocket();
      },
    };
  }

  global.PetVoiceSocket = {
    DEFAULT_WS_PORT,
    isLocalOrLanHost,
    validateLocalWsUrl,
    resolveDefaultWsUrl,
    createVoiceSocketClient,
  };
})(window);
