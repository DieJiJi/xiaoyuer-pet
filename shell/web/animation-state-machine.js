/**
 * animation-state-machine.js
 * 小鱼儿桌宠 2D 透明 WebM 动画状态机（纯逻辑模块，零 Electron API、零远程 URL）。
 *
 * 支持状态：
 *   idle / listening / thinking / speaking / happy / sad / sleepy / excited / calm
 *
 * 驱动源：
 *   - 本地壳 WebSocket 事件（voice state / emotion / speaking level / online）
 *   - 桌宠交互事件（click / drag）
 *
 * 核心能力：
 *   - 候选片段匹配（trigger -> state+emotion -> state -> idle fallback）
 *   - 权重随机抽取 + 冷却时间防重复
 *   - 交叉淡入淡出时长透传（crossfadeMs）
 *   - 非循环片段播完或超时后自动回归 idle（或当前活跃语音态）
 *   - 片段缺失或解码失败时自动标记不可用并优雅回退 PNG 渲染
 */
(function (root) {
  "use strict";

  const ALL_STATES = [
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
  const VOICE_STATES = ["idle", "listening", "thinking", "speaking"];
  const EMOTION_STATES = ["calm", "happy", "excited", "sleepy", "sad", "shy"];

  const DEFAULT_CROSSFADE_MS = 220;
  const RETURN_IDLE_BUFFER_MS = 350;
  const SPEAKING_LEVEL_THRESHOLD = 0.05;

  // 默认动作片段友好中文名映射表
  const DEFAULT_CLIP_LABELS = {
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

  // 手动菜单展示顺序（按该顺序优先展示，同时按 file 去重避免 speaking_* / idle_calm_02 重复）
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

  function resolveClipLabel(clip) {
    if (!clip) {
      return "";
    }
    if (typeof clip.label === "string" && clip.label.trim()) {
      return clip.label.trim();
    }
    if (DEFAULT_CLIP_LABELS[clip.id]) {
      return DEFAULT_CLIP_LABELS[clip.id];
    }
    return clip.id;
  }

  function isAliasClipId(id) {
    return /^speaking_/.test(id) || id === "idle_calm_02";
  }

  function normalizeFromList(value, list, fallback) {
    if (typeof value === "string") {
      const key = value.trim().toLowerCase();
      if (list.indexOf(key) !== -1) {
        return key;
      }
    }
    return fallback;
  }

  function createAnimationStateMachine(options) {
    const opts = options || {};
    const nowFn = typeof opts.now === "function" ? opts.now : () => Date.now();
    const rngFn = typeof opts.rng === "function" ? opts.rng : () => Math.random();
    const setTimerFn =
      typeof opts.setTimer === "function"
        ? opts.setTimer
        : (fn, ms) => setTimeout(fn, ms);
    const clearTimerFn =
      typeof opts.clearTimer === "function"
        ? opts.clearTimer
        : (id) => clearTimeout(id);
    const onTransition = typeof opts.onTransition === "function" ? opts.onTransition : () => {};

    let pack = {
      ok: false,
      fallback: "png",
      defaultCrossfadeMs: DEFAULT_CROSSFADE_MS,
      clips: [],
    };
    let clips = [];
    let brokenClipIds = Object.create(null);
    let lastPlayedAt = Object.create(null);

    let online = false;
    let voiceState = "idle";
    let emotion = "calm";
    let pendingEmotion = null;
    let currentState = "idle";
    let speakingLevel = 0;
    let dragging = false;
    let activeClip = null;
    let manualClipId = null;
    let returnTimer = null;
    let idleRotateTimer = null;

    function clearReturnTimer() {
      if (returnTimer !== null) {
        clearTimerFn(returnTimer);
        returnTimer = null;
      }
      if (idleRotateTimer !== null) {
        clearTimerFn(idleRotateTimer);
        idleRotateTimer = null;
      }
    }

    function getIdleRotateMs() {
      if (typeof opts.idleRotateMs === "number" && Number.isFinite(opts.idleRotateMs)) {
        return Math.max(0, opts.idleRotateMs);
      }
      if (pack && typeof pack.idleRotateMs === "number" && Number.isFinite(pack.idleRotateMs)) {
        return Math.max(0, pack.idleRotateMs);
      }
      return 0;
    }

    function getBaseState() {
      if (voiceState !== "idle") {
        return voiceState;
      }
      return "idle";
    }

    function getAvailableClips() {
      const out = [];
      for (let i = 0; i < clips.length; i += 1) {
        const c = clips[i];
        if (!brokenClipIds[c.id]) {
          out.push(c);
        }
      }
      return out;
    }

    function filterCandidates(targetState, targetEmotion, trigger, reason) {
      const pool = getAvailableClips();
      if (!pool.length) {
        return [];
      }

      if (trigger) {
        const byTriggerAndEmotion = pool.filter(
          (c) =>
            Array.isArray(c.triggers) &&
            c.triggers.indexOf(trigger) !== -1 &&
            Array.isArray(c.emotions) &&
            c.emotions.indexOf(targetEmotion) !== -1
        );
        if (byTriggerAndEmotion.length) {
          return byTriggerAndEmotion;
        }
        const byTrigger = pool.filter(
          (c) => Array.isArray(c.triggers) && c.triggers.indexOf(trigger) !== -1
        );
        if (byTrigger.length) {
          return byTrigger;
        }
      }

      // 待机轮播时合并所有 idle / calm 片段，避免一直停留在同一两个循环片段
      if (reason === "idle_rotate" && (targetState === "idle" || targetState === "calm")) {
        const idlePool = pool.filter((c) => c.state === "idle" || c.state === "calm");
        if (idlePool.length) {
          return idlePool;
        }
      }

      const byStateAndEmotion = pool.filter(
        (c) =>
          (c.state === targetState || c.category === targetState) &&
          Array.isArray(c.emotions) &&
          c.emotions.indexOf(targetEmotion) !== -1
      );
      if (byStateAndEmotion.length) {
        return byStateAndEmotion;
      }

      const byState = pool.filter(
        (c) => c.state === targetState || c.category === targetState
      );
      if (byState.length) {
        return byState;
      }

      // speaking 无专属片段时，优先按当前情绪借用对应情绪片段，保证说话态仍有动画
      if (targetState === "speaking") {
        const bySpeakingEmotion = pool.filter(
          (c) =>
            c.state === targetEmotion ||
            (Array.isArray(c.emotions) && c.emotions.indexOf(targetEmotion) !== -1 && c.state !== "listening" && c.state !== "thinking")
        );
        if (bySpeakingEmotion.length) {
          return bySpeakingEmotion;
        }
      }

      // 情绪态无专属片段时，尝试按情绪标签匹配 idle 片段
      if (EMOTION_STATES.indexOf(targetState) !== -1) {
        const byIdleEmotion = pool.filter(
          (c) =>
            c.state === "idle" &&
            Array.isArray(c.emotions) &&
            c.emotions.indexOf(targetState) !== -1
        );
        if (byIdleEmotion.length) {
          return byIdleEmotion;
        }
      }

      // 兜底：当目标为 idle 或 calm 时回退到任意 idle/calm 片段
      if (targetState === "idle" || targetState === "calm") {
        const idleAny = pool.filter((c) => c.state === "idle" || c.state === "calm");
        if (idleAny.length) {
          return idleAny;
        }
      }

      return [];
    }

    function pickWeightedClip(candidates, nowMs, avoidCurrent) {
      if (!candidates.length) {
        return null;
      }
      const ready = candidates.filter((c) => {
        if (avoidCurrent && activeClip && c.id === activeClip.id) {
          return false;
        }
        const prev = lastPlayedAt[c.id];
        if (prev === undefined) {
          return true;
        }
        const cd = typeof c.cooldownMs === "number" ? c.cooldownMs : 0;
        return nowMs - prev >= cd;
      });

      let chosenPool = ready;
      if (!chosenPool.length) {
        // 全部处于冷却时放宽冷却，优先避开当前正在播的片段
        const nonCurrent = activeClip
          ? candidates.filter((c) => c.id !== activeClip.id)
          : candidates;
        chosenPool = nonCurrent.length ? nonCurrent : candidates;
      }

      let totalWeight = 0;
      for (let i = 0; i < chosenPool.length; i += 1) {
        totalWeight += chosenPool[i].weight > 0 ? chosenPool[i].weight : 1;
      }
      const roll = Math.max(0, Math.min(0.9999999, Number(rngFn()) || 0)) * totalWeight;
      let acc = 0;
      for (let i = 0; i < chosenPool.length; i += 1) {
        acc += chosenPool[i].weight > 0 ? chosenPool[i].weight : 1;
        if (roll < acc) {
          return chosenPool[i];
        }
      }
      return chosenPool[chosenPool.length - 1];
    }

    function scheduleReturnToIdle(clip) {
      clearReturnTimer();
      if (!clip) {
        return;
      }
      if (!clip.loop) {
        const waitMs = Math.max(300, (clip.durationMs || 3000) + RETURN_IDLE_BUFFER_MS);
        const expectedClipId = clip.id;
        returnTimer = setTimerFn(() => {
          returnTimer = null;
          if (activeClip && activeClip.id === expectedClipId && !dragging) {
            manualClipId = null;
            transitionTo(getBaseState(), "return_idle", null);
          }
        }, waitMs);
        return;
      }
      // 手动选择的循环片段持续播放，不启动待机自动轮播定时器
      if (manualClipId && clip.id === manualClipId) {
        return;
      }
      // 循环态待机片段按 idleRotateMs 定期轮播到其他 idle/calm 片段
      const rotateMs = getIdleRotateMs();
      if (rotateMs > 0 && (currentState === "idle" || currentState === "calm") && !dragging) {
        const idlePool = getAvailableClips().filter((c) => c.state === "idle" || c.state === "calm");
        if (idlePool.length > 1) {
          const expectedClipId = clip.id;
          const jitter = Math.round(rotateMs * (0.85 + 0.3 * (Number(rngFn()) || 0)));
          idleRotateTimer = setTimerFn(() => {
            idleRotateTimer = null;
            if (
              activeClip &&
              activeClip.id === expectedClipId &&
              !dragging &&
              (currentState === "idle" || currentState === "calm") &&
              voiceState === "idle"
            ) {
              transitionTo("idle", "idle_rotate", null);
            }
          }, Math.max(1000, jitter));
        }
      }
    }

    function emit(reason, clip) {
      const crossfadeMs =
        pack && typeof pack.defaultCrossfadeMs === "number"
          ? pack.defaultCrossfadeMs
          : DEFAULT_CROSSFADE_MS;
      const decision = {
        state: currentState,
        voiceState,
        emotion,
        speakingLevel,
        online,
        dragging,
        clip: clip || null,
        fallback: clip ? "webm" : "png",
        crossfadeMs,
        reason,
        manual: Boolean(manualClipId),
        manualClipId,
      };
      onTransition(decision);
      return decision;
    }

    function transitionTo(nextState, reason, trigger) {
      const normalized = normalizeFromList(nextState, ALL_STATES, "idle");
      // 语音服务离线时仍播放 idle 动作包动画，仅在无可用片段或视频失败时回退 PNG
      currentState = online ? normalized : "idle";
      manualClipId = null;
      clearReturnTimer();

      const candidates = filterCandidates(currentState, emotion, online ? trigger : null, reason);
      const nowMs = nowFn();
      const selected = pickWeightedClip(candidates, nowMs, reason === "idle_rotate");

      if (!selected) {
        activeClip = null;
        return emit(reason ? `${reason}:fallback_png` : "fallback_png", null);
      }

      activeClip = selected;
      lastPlayedAt[selected.id] = nowMs;
      scheduleReturnToIdle(selected);
      return emit(reason || "transition", selected);
    }

    return {
      setMotionPack(nextPack) {
        pack = nextPack && typeof nextPack === "object" ? nextPack : { ok: false, clips: [] };
        clips = Array.isArray(pack.clips) ? pack.clips.slice() : [];
        brokenClipIds = Object.create(null);
        return transitionTo(currentState, "pack_loaded", null);
      },

      setOnline(nextOnline) {
        const val = Boolean(nextOnline);
        if (val === online) {
          return this.getSnapshot();
        }
        online = val;
        if (!online) {
          dragging = false;
          voiceState = "idle";
          speakingLevel = 0;
          return transitionTo("idle", "offline", null);
        }
        return transitionTo(getBaseState(), "online", null);
      },

      setVoiceState(nextVoiceState) {
        const norm = normalizeFromList(nextVoiceState, VOICE_STATES, "idle");
        voiceState = norm;
        if (norm !== "speaking") {
          speakingLevel = 0;
        }
        if (dragging) {
          return this.getSnapshot();
        }
        if (norm === "idle" && online && pendingEmotion) {
          const emo = pendingEmotion;
          pendingEmotion = null;
          if (filterCandidates(emo, emo, null, "emotion_after_voice").length > 0) {
            return transitionTo(emo, "emotion_after_voice", null);
          }
        }
        return transitionTo(norm, "voice_state", null);
      },

      setEmotion(nextEmotion) {
        const norm = normalizeFromList(nextEmotion, EMOTION_STATES, "calm");
        const changed = norm !== emotion;
        emotion = norm;
        if (!online || dragging) {
          return this.getSnapshot();
        }
        // 语音忙碌时（listening/thinking/speaking）保留语音主状态，暂存非 calm 情绪待回到空闲态播放
        if (voiceState === "idle") {
          pendingEmotion = null;
          if (changed || currentState === "idle") {
            return transitionTo(norm, "emotion", null);
          }
        } else if (norm !== "calm") {
          pendingEmotion = norm;
        }
        return this.getSnapshot();
      },

      setSpeakingLevel(level) {
        const num = Number(level);
        speakingLevel = Number.isFinite(num) ? Math.max(0, Math.min(1, num)) : 0;
        if (!online || dragging) {
          return this.getSnapshot();
        }
        if (speakingLevel >= SPEAKING_LEVEL_THRESHOLD && currentState !== "speaking") {
          voiceState = "speaking";
          return transitionTo("speaking", "speaking_level", null);
        }
        return this.getSnapshot();
      },

      triggerClick() {
        if (!online || dragging) {
          return this.getSnapshot();
        }
        // 语音交互进行中时不抢占主状态
        if (voiceState !== "idle") {
          return this.getSnapshot();
        }
        const target = emotion === "sad" || emotion === "sleepy" ? emotion : "happy";
        return transitionTo(target, "click", "click");
      },

      setDragging(isDragging) {
        const next = Boolean(isDragging);
        if (!online) {
          dragging = false;
          return this.getSnapshot();
        }
        if (next === dragging) {
          return this.getSnapshot();
        }
        dragging = next;
        if (dragging) {
          return transitionTo("excited", "drag_start", "drag");
        }
        return transitionTo(getBaseState(), "drag_end", null);
      },

      onClipEnded(clipId) {
        if (!activeClip) {
          return this.getSnapshot();
        }
        if (clipId && activeClip.id !== clipId) {
          return this.getSnapshot();
        }
        if (activeClip.loop) {
          return this.getSnapshot();
        }
        clearReturnTimer();
        if (dragging) {
          return this.getSnapshot();
        }
        manualClipId = null;
        return transitionTo(getBaseState(), "clip_ended", null);
      },

      onClipFailed(clipId) {
        if (clipId) {
          brokenClipIds[clipId] = true;
        } else if (activeClip) {
          brokenClipIds[activeClip.id] = true;
        }
        if (activeClip && (!clipId || activeClip.id === clipId)) {
          activeClip = null;
          manualClipId = null;
          clearReturnTimer();
          return transitionTo(currentState, "clip_failed", dragging ? "drag" : null);
        }
        return this.getSnapshot();
      },

      getAvailableClips() {
        return getAvailableClips().slice();
      },

      getManualMenuItems() {
        const pool = getAvailableClips();
        const byFile = Object.create(null);
        // 优先选择非 alias 且存在于 DEFAULT_CLIP_LABELS 中的片段
        for (let i = 0; i < pool.length; i += 1) {
          const c = pool[i];
          const key = c.file || c.id;
          const prev = byFile[key];
          if (!prev) {
            byFile[key] = c;
            continue;
          }
          const prevScore = (isAliasClipId(prev.id) ? 0 : 2) + (DEFAULT_CLIP_LABELS[prev.id] ? 1 : 0);
          const curScore = (isAliasClipId(c.id) ? 0 : 2) + (DEFAULT_CLIP_LABELS[c.id] ? 1 : 0);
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
          file: c.file,
          label: resolveClipLabel(c),
          state: c.state,
          loop: Boolean(c.loop),
          durationMs: c.durationMs,
        }));
      },

      playClipById(clipId) {
        if (typeof clipId !== "string" || !clipId.trim()) {
          return this.getSnapshot();
        }
        const id = clipId.trim();
        const selected = getAvailableClips().find((c) => c.id === id);
        if (!selected) {
          return this.getSnapshot();
        }
        clearReturnTimer();
        manualClipId = selected.id;
        currentState = selected.state || "idle";
        activeClip = selected;
        lastPlayedAt[selected.id] = nowFn();
        scheduleReturnToIdle(selected);
        return emit("manual_select", selected);
      },

      clearManualClip() {
        manualClipId = null;
        return transitionTo(online ? getBaseState() : "idle", "manual_auto", null);
      },

      getSnapshot() {
        return {
          state: currentState,
          voiceState,
          emotion,
          speakingLevel,
          online,
          dragging,
          clip: activeClip,
          fallback: activeClip ? "webm" : "png",
          brokenCount: Object.keys(brokenClipIds).length,
          manual: Boolean(manualClipId),
          manualClipId,
        };
      },

      destroy() {
        clearReturnTimer();
        manualClipId = null;
        activeClip = null;
      },
    };
  }

  const api = {
    ALL_STATES,
    VOICE_STATES,
    EMOTION_STATES,
    DEFAULT_CLIP_LABELS,
    MANUAL_MENU_ORDER,
    createAnimationStateMachine,
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  if (root) {
    root.PetAnimationStateMachine = api;
  }
})(typeof window !== "undefined" ? window : globalThis);
