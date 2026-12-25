/**
 * app.js
 * 小鱼儿桌宠 跨端主控制器（同一套 HTML/JS 同时运行于 Electron 透明壳与平板全屏浏览器）。
 *
 * 严格保持零 Electron API：
 * - 桌面壳能力仅通过可选的 window.petHost 宿主适配器调用；
 * - 平板/浏览器环境下自动启用全屏响应式舞台与触控/指针自由拖拽。
 */
(function (global) {
  "use strict";

  const host = global.petHost && global.petHost.kind === "electron" ? global.petHost : null;
  const isElectronHost = Boolean(host);

  const STATE_LABELS = {
    idle: "待命",
    listening: "在听…",
    thinking: "思考中…",
    speaking: "说话中",
  };

  const EMOTION_LABELS = {
    calm: "平静",
    happy: "开心",
    excited: "兴奋",
    sleepy: "犯困",
    sad: "委屈",
    shy: "害羞",
  };

  document.body.classList.add(isElectronHost ? "mode-electron" : "mode-browser");

  const petContainer = document.getElementById("pet-container");
  const petStage = document.getElementById("pet-stage");
  const statusBadge = document.getElementById("status-badge");
  const statusDot = document.getElementById("status-dot");
  const statusLabel = document.getElementById("status-label");
  const btnMic = document.getElementById("btn-mic");
  const btnStopSpeech = document.getElementById("btn-stop-speech");
  const btnPassthrough = document.getElementById("btn-passthrough");
  const btnFullscreen = document.getElementById("btn-fullscreen");
  const motionMenu = document.getElementById("motion-menu");
  const contextMenuMain = document.getElementById("context-menu-main");
  const motionSubmenuBridge = document.getElementById("motion-submenu-bridge");
  const motionSubmenu = document.getElementById("motion-submenu");
  const btnWsConfig = document.getElementById("btn-ws-config");
  const wsDialog = document.getElementById("ws-dialog");
  const wsForm = document.getElementById("ws-form");
  const wsInput = document.getElementById("ws-input");
  const wsError = document.getElementById("ws-error");
  const btnWsReset = document.getElementById("btn-ws-reset");
  const btnWsCancel = document.getElementById("btn-ws-cancel");
  const skillToast = document.getElementById("skill-toast");
  const skillConfirmDialog = document.getElementById("skill-confirm-dialog");
  const skillConfirmTitle = document.getElementById("skill-confirm-title");
  const skillConfirmTimer = document.getElementById("skill-confirm-timer");
  const skillConfirmSummary = document.getElementById("skill-confirm-summary");
  const skillConfirmReason = document.getElementById("skill-confirm-reason");
  const skillConfirmRememberWrap = document.getElementById("skill-confirm-remember-wrap");
  const chkSkillRemember = document.getElementById("chk-skill-remember");
  const btnSkillDeny = document.getElementById("btn-skill-deny");
  const btnSkillApprove = document.getElementById("btn-skill-approve");

  // 1. 初始化角色渲染器与透明 WebM 动画状态机（无 WebM 时自动回退 PNG 情绪图）
  const renderer = global.PetAvatar.createPlaceholderRenderer();
  renderer.mount(petStage);

  const animMachine =
    global.PetAnimationStateMachine &&
    typeof global.PetAnimationStateMachine.createAnimationStateMachine === "function"
      ? global.PetAnimationStateMachine.createAnimationStateMachine({
          onTransition(decision) {
            petContainer.setAttribute("data-anim-state", decision.state);
            petContainer.setAttribute("data-render-mode", decision.fallback);
            if (typeof renderer.applyMotionDecision === "function") {
              renderer.applyMotionDecision(decision);
            }
          },
        })
      : null;

  if (animMachine && typeof renderer.setMotionCallbacks === "function") {
    renderer.setMotionCallbacks({
      onClipEnded(clipId) {
        animMachine.onClipEnded(clipId);
      },
      onClipFailed(clipId) {
        animMachine.onClipFailed(clipId);
      },
    });
  }

  if (
    animMachine &&
    global.PetMotionLoader &&
    typeof global.PetMotionLoader.loadMotionPack === "function"
  ) {
    global.PetMotionLoader.loadMotionPack()
      .then((pack) => {
        animMachine.setMotionPack(pack);
      })
      .catch(() => {
        // 加载异常时保持 PNG 优雅回退
      });
  }

  let currentOnline = false;
  let currentState = "idle";
  let currentEmotion = "calm";
  let currentMicPaused = false;
  let currentMode = "local";
  let currentPassthroughEnabled = true;
  let currentGhostLock = false;
  let registeredSkills = [];
  let skillToastTimer = null;
  let activeSkillConfirm = null;
  let skillConfirmCountdownTimer = null;

  const SKILL_TIER_LABELS = {
    expression: "表现",
    read_only: "只读",
    sensitive: "需确认",
  };

  function showSkillToast(text, isError) {
    if (!skillToast || !text) {
      return;
    }
    if (skillToastTimer !== null) {
      clearTimeout(skillToastTimer);
      skillToastTimer = null;
    }
    skillToast.textContent = String(text);
    skillToast.classList.toggle("is-error", Boolean(isError));
    skillToast.classList.remove("hidden");
    skillToastTimer = setTimeout(() => {
      skillToastTimer = null;
      skillToast.classList.add("hidden");
    }, 4000);
  }

  function isSkillConfirmOpen() {
    return Boolean(activeSkillConfirm && skillConfirmDialog && !skillConfirmDialog.classList.contains("hidden"));
  }

  function closeSkillConfirm(replyApproved, remember) {
    const pending = activeSkillConfirm;
    activeSkillConfirm = null;
    if (skillConfirmCountdownTimer !== null) {
      clearInterval(skillConfirmCountdownTimer);
      skillConfirmCountdownTimer = null;
    }
    if (skillConfirmDialog) {
      skillConfirmDialog.classList.add("hidden");
    }
    if (chkSkillRemember) {
      chkSkillRemember.checked = false;
    }
    if (skillConfirmRememberWrap) {
      skillConfirmRememberWrap.classList.add("hidden");
    }
    if (pending && typeof replyApproved === "boolean") {
      const shouldRemember = Boolean(replyApproved && pending.can_remember && remember);
      wsClient.sendSkillConfirmReply(pending.call_id, pending.nonce, replyApproved, shouldRemember);
    }
    if (isElectronHost && typeof host.setConfirmActive === "function") {
      host.setConfirmActive(false);
    }
    if (!isMotionMenuOpen() && typeof notifyMenuOverBody === "function") {
      notifyMenuOverBody(false);
    }
  }

  function openSkillConfirmDialog(req) {
    if (!skillConfirmDialog || !req || !req.call_id || !req.nonce) {
      return;
    }
    closeMotionMenu();
    if (activeSkillConfirm) {
      closeSkillConfirm(false, false);
    }
    const expiresMs = Math.max(1000, Number(req.expires_in_ms) || 15000);
    const deadline = Date.now() + expiresMs;
    const canRemember = Boolean(req.can_remember);
    activeSkillConfirm = {
      call_id: req.call_id,
      nonce: req.nonce,
      can_remember: canRemember,
      deadline,
    };

    if (skillConfirmTitle) {
      skillConfirmTitle.textContent = `确认执行：${req.skill_name || req.skill_id || "敏感技能"}`;
    }
    if (skillConfirmSummary) {
      const baseSummary = req.summary || "该操作属于敏感权限，需要你的确认后才会执行。";
      const voiceTip = canRemember
        ? "（可点击【允许】或说“确认”/“以后直接打开”/“取消”）"
        : "（可点击【允许】或直接说“确认”/“取消”）";
      skillConfirmSummary.textContent = `${baseSummary}${voiceTip}`;
    }
    if (skillConfirmReason) {
      if (req.reason) {
        skillConfirmReason.textContent = `来源说明：${req.reason}`;
        skillConfirmReason.classList.remove("hidden");
      } else {
        skillConfirmReason.textContent = "";
        skillConfirmReason.classList.add("hidden");
      }
    }
    if (chkSkillRemember) {
      chkSkillRemember.checked = false;
    }
    if (skillConfirmRememberWrap) {
      skillConfirmRememberWrap.classList.toggle("hidden", !canRemember);
    }

    const updateTimer = () => {
      if (!activeSkillConfirm) {
        return;
      }
      const leftSec = Math.max(0, Math.ceil((activeSkillConfirm.deadline - Date.now()) / 1000));
      if (skillConfirmTimer) {
        skillConfirmTimer.textContent = `${leftSec}s`;
      }
      if (leftSec <= 0) {
        closeSkillConfirm(false, false);
      }
    };
    updateTimer();
    skillConfirmCountdownTimer = setInterval(updateTimer, 250);
    skillConfirmDialog.classList.remove("hidden");
    if (isElectronHost && typeof host.setConfirmActive === "function") {
      host.setConfirmActive(true);
    }
    if (typeof notifyMenuOverBody === "function") {
      notifyMenuOverBody(true);
    } else if (isElectronHost && typeof host.setOverBody === "function") {
      host.setOverBody(true);
    }
  }

  if (btnSkillDeny) {
    btnSkillDeny.addEventListener("click", () => closeSkillConfirm(false, false));
  }
  if (btnSkillApprove) {
    btnSkillApprove.addEventListener("click", () => {
      const remember = Boolean(chkSkillRemember && chkSkillRemember.checked);
      closeSkillConfirm(true, remember);
    });
  }

  const SCALE_STORAGE_KEY = "pet_scale_v1";
  const MIN_SCALE = 0.5;
  const MAX_SCALE = 2.0;
  const SCALE_STEP = 0.1;

  function clampScale(value) {
    const num = Number(value);
    if (!Number.isFinite(num)) {
      return 1.0;
    }
    const clamped = Math.max(MIN_SCALE, Math.min(MAX_SCALE, num));
    return Math.round(clamped * 100) / 100;
  }

  function loadStoredScale() {
    try {
      const raw = global.localStorage && global.localStorage.getItem(SCALE_STORAGE_KEY);
      if (raw !== null && raw !== "") {
        return clampScale(raw);
      }
    } catch (_err) {
      // ignore storage errors
    }
    return 1.0;
  }

  function saveStoredScale(scale) {
    try {
      if (global.localStorage) {
        global.localStorage.setItem(SCALE_STORAGE_KEY, String(clampScale(scale)));
      }
    } catch (_err) {
      // ignore storage errors
    }
  }

  let currentScale = loadStoredScale();
  let activeMenuScaleSlider = null;
  let activeMenuScaleValue = null;
  let isSliderResizing = false;
  let sliderResizeResetTimer = null;
  let scaleRafId = null;
  let pendingHostScale = null;

  function markSliderResizing() {
    isSliderResizing = true;
    if (sliderResizeResetTimer !== null) {
      clearTimeout(sliderResizeResetTimer);
    }
    sliderResizeResetTimer = setTimeout(() => {
      sliderResizeResetTimer = null;
      isSliderResizing = false;
    }, 320);
  }

  function renderScaleControls() {
    if (activeMenuScaleSlider) {
      activeMenuScaleSlider.value = String(currentScale);
    }
    if (activeMenuScaleValue) {
      activeMenuScaleValue.textContent = `${Math.round(currentScale * 100)}%`;
    }
    if (!isElectronHost) {
      const baseW = window.innerWidth >= 720 && window.innerHeight >= 540 ? 340 : 280;
      const baseH = window.innerWidth >= 720 && window.innerHeight >= 540 ? 430 : 360;
      petContainer.style.width = `${Math.round(baseW * currentScale)}px`;
      petContainer.style.height = `${Math.round(baseH * currentScale)}px`;
    }
    petContainer.setAttribute("data-scale", String(currentScale));
  }

  function applyScale(nextScale, notifyHost, smoothLive) {
    const clamped = clampScale(nextScale);
    currentScale = clamped;
    saveStoredScale(clamped);
    renderScaleControls();
    if (notifyHost && isElectronHost && typeof host.setScale === "function") {
      if (smoothLive) {
        pendingHostScale = clamped;
        if (scaleRafId === null) {
          scaleRafId = global.requestAnimationFrame(() => {
            scaleRafId = null;
            if (pendingHostScale !== null) {
              const target = pendingHostScale;
              pendingHostScale = null;
              host.setScale(target);
            }
          });
        }
      } else {
        pendingHostScale = null;
        host.setScale(clamped);
      }
    }
  }

  renderScaleControls();

  function renderMicButton() {
    if (!btnMic) {
      return;
    }
    if (!currentOnline) {
      btnMic.disabled = true;
      btnMic.textContent = "麦:离线";
      btnMic.setAttribute("aria-pressed", "false");
      btnMic.classList.remove("active", "paused");
      return;
    }
    btnMic.disabled = false;
    btnMic.setAttribute("aria-pressed", String(currentMicPaused));
    btnMic.textContent = currentMicPaused ? "麦:暂停" : "麦:开";
    btnMic.classList.toggle("paused", currentMicPaused);
    btnMic.classList.toggle("active", !currentMicPaused);
  }

  function renderStatusHud(extraOfflineHint) {
    petContainer.setAttribute("data-online", String(currentOnline));
    petContainer.setAttribute("data-emotion", currentEmotion);
    petContainer.setAttribute("data-state", currentOnline ? currentState : "offline");
    petContainer.setAttribute("data-mic-paused", String(currentMicPaused));

    if (!currentOnline) {
      statusDot.className = "dot dot-offline";
      statusLabel.textContent = extraOfflineHint || "离线 · 重连中";
      if (btnStopSpeech) {
        btnStopSpeech.classList.add("hidden");
      }
      return;
    }

    const validState = STATE_LABELS[currentState] ? currentState : "idle";
    statusDot.className = `dot dot-${validState}`;
    const emoText = EMOTION_LABELS[currentEmotion] || "平静";
    const stateText =
      currentMicPaused && validState === "idle" ? "麦已暂停" : STATE_LABELS[validState];
    const modePrefix = currentMode === "cloud" ? "云端" : "本地";
    petContainer.setAttribute("data-mode", currentMode);
    statusLabel.textContent = `[${modePrefix}] ${emoText} · ${stateText}`;
    if (btnStopSpeech) {
      const canStop = validState === "speaking" || validState === "thinking";
      btnStopSpeech.classList.toggle("hidden", !canStop);
    }
  }

  // 2. 启动本地语音服务 WebSocket 连接（自动离线降级与重连）
  const wsClient = global.PetVoiceSocket.createVoiceSocketClient({
    onOnline() {
      currentOnline = true;
      renderer.setOnline(true);
      if (animMachine) {
        animMachine.setOnline(true);
      }
      renderMicButton();
      renderStatusHud();
    },
    onOffline(info) {
      currentOnline = false;
      currentState = "idle";
      renderer.setOnline(false);
      renderer.setMouthLevel(0);
      if (animMachine) {
        animMachine.setOnline(false);
      }
      renderMicButton();
      const sec = info && info.retryInMs ? Math.max(1, Math.round(info.retryInMs / 1000)) : null;
      renderStatusHud(sec ? `语音离线 · ${sec}s 重试` : "语音离线");
    },
    onState(nextState) {
      if (typeof nextState === "string" && STATE_LABELS[nextState]) {
        currentState = nextState;
      } else {
        currentState = "idle";
      }
      if (currentState !== "speaking") {
        renderer.setMouthLevel(0);
      }
      if (animMachine) {
        animMachine.setVoiceState(currentState);
      }
      renderStatusHud();
    },
    onEmotion(nextEmotion) {
      currentEmotion = renderer.setEmotion(nextEmotion);
      if (animMachine) {
        animMachine.setEmotion(currentEmotion);
      }
      renderStatusHud();
    },
    onLevel(level) {
      if (currentOnline) {
        renderer.setMouthLevel(level);
        if (animMachine) {
          animMachine.setSpeakingLevel(level);
        }
      }
    },
    onMicPaused(paused) {
      currentMicPaused = Boolean(paused);
      renderMicButton();
      renderStatusHud();
    },
    onMode(mode) {
      currentMode = mode === "cloud" ? "cloud" : "local";
      renderStatusHud();
    },
    onBubble(msg) {
      if (!msg || !msg.text) {
        return;
      }
      showSkillToast(msg.text, Boolean(msg.is_error));
    },
    onSkills(skills) {
      registeredSkills = Array.isArray(skills) ? skills.slice() : [];
    },
    onMotion(motion) {
      if (!animMachine || !motion) {
        return;
      }
      if (motion.clipId && typeof animMachine.playClipById === "function") {
        animMachine.playClipById(motion.clipId);
      } else if (motion.state && typeof animMachine.setEmotion === "function") {
        animMachine.setEmotion(motion.state);
      }
    },
    onSkillConfirmRequest(req) {
      openSkillConfirmDialog(req);
    },
    onSkillConfirmClosed(info) {
      if (!activeSkillConfirm) {
        return;
      }
      if (!info || !info.call_id || info.call_id === activeSkillConfirm.call_id) {
        closeSkillConfirm(undefined);
      }
    },
    onSkillResult(res) {
      if (!res || !res.message) {
        return;
      }
      showSkillToast(res.message, !res.ok);
    },
    onSpeechStopped() {
      renderer.setMouthLevel(0);
      if (animMachine) {
        animMachine.setSpeakingLevel(0);
      }
      renderStatusHud();
    },
  });

  function triggerStopSpeech(source) {
    renderer.setMouthLevel(0);
    if (animMachine) {
      animMachine.setSpeakingLevel(0);
    }
    if (wsClient.isConnected()) {
      wsClient.stopSpeech(source || "ui");
    }
  }

  renderMicButton();
  renderStatusHud("连接语音服务…");
  wsClient.start();

  if (btnStopSpeech) {
    btnStopSpeech.addEventListener("click", () => {
      triggerStopSpeech("ui");
    });
  }

  // 点击麦克风开关发送暂停/恢复控制消息，由服务端回显状态驱动 UI 更新
  if (btnMic) {
    btnMic.addEventListener("click", () => {
      if (!wsClient.isConnected()) {
        return;
      }
      wsClient.setMicPaused(!currentMicPaused);
    });
  }

  // 点击离线徽标立即重连
  statusBadge.addEventListener("click", () => {
    if (!wsClient.isConnected()) {
      renderStatusHud("正在重连…");
      wsClient.reconnectNow();
    }
  });

  // =====================================================================
  // 2B. 完整右键上下文菜单（含“切换动作 ▸”悬停侧边子菜单；选择 / 点外部 / Esc 关闭）
  // =====================================================================

  const SUBMENU_CLOSE_DELAY_MS = 350;
  let motionMenuOpen = false;
  let motionSubmenuOpen = false;
  let activeSubmenuKind = null;
  let submenuCloseTimer = null;
  let motionSubmenuTrigger = null;
  let motionSubmenuSide = "right";
  let lastSubmenuAnchor = null;
  let lastPointerPos = null;
  let notifyMenuOverBody = null;

  function isMotionMenuOpen() {
    return motionMenuOpen && Boolean(motionMenu) && !motionMenu.classList.contains("hidden");
  }

  function clearSubmenuCloseTimer() {
    if (submenuCloseTimer !== null) {
      clearTimeout(submenuCloseTimer);
      submenuCloseTimer = null;
    }
  }

  function hideSubmenuBridge() {
    if (motionSubmenuBridge) {
      motionSubmenuBridge.classList.add("hidden");
    }
  }

  function getSubmenuHoverStatus(point) {
    if (
      !point ||
      !motionSubmenuOpen ||
      !contextMenuMain ||
      !motionSubmenu ||
      !motionSubmenuTrigger ||
      motionSubmenu.classList.contains("hidden")
    ) {
      return null;
    }
    const mainRect = contextMenuMain.getBoundingClientRect();
    const triggerRect = motionSubmenuTrigger.getBoundingClientRect();
    const submenuRect = motionSubmenu.getBoundingClientRect();
    if (
      global.PetMenuLayout &&
      typeof global.PetMenuLayout.shouldKeepSubmenuOpen === "function"
    ) {
      return global.PetMenuLayout.shouldKeepSubmenuOpen({
        point,
        mainRect,
        triggerRect,
        submenuRect,
        side: motionSubmenuSide,
        anchorPoint: lastSubmenuAnchor,
        unionPad: 2,
        bridgePad: 10,
        triangleMargin: 10,
      });
    }
    const pad = 2;
    const inRect = (r) =>
      point.x >= r.left - pad &&
      point.x <= r.right + pad &&
      point.y >= r.top - pad &&
      point.y <= r.bottom + pad;
    const inSubmenu = inRect(submenuRect);
    const inTrigger = inRect(triggerRect);
    const inMain = inRect(mainRect);
    return {
      keepOpen: inSubmenu || inTrigger,
      inSubmenu,
      inTrigger,
      inBridge: false,
      inSafeTriangle: false,
      inMain,
      inUnion: inMain || inSubmenu,
    };
  }

  function closeMotionSubmenu() {
    clearSubmenuCloseTimer();
    motionSubmenuOpen = false;
    activeSubmenuKind = null;
    lastSubmenuAnchor = null;
    hideSubmenuBridge();
    if (motionSubmenuTrigger) {
      motionSubmenuTrigger.classList.remove("is-submenu-open");
      motionSubmenuTrigger.setAttribute("aria-expanded", "false");
    }
    if (motionSubmenu) {
      motionSubmenu.classList.add("hidden");
      motionSubmenu.innerHTML = "";
    }
  }

  function scheduleCloseMotionSubmenu(delayMs) {
    if (!motionSubmenuOpen) {
      return;
    }
    if (submenuCloseTimer !== null) {
      return;
    }
    const wait = Number.isFinite(Number(delayMs)) ? Number(delayMs) : SUBMENU_CLOSE_DELAY_MS;
    submenuCloseTimer = setTimeout(() => {
      submenuCloseTimer = null;
      const status = getSubmenuHoverStatus(lastPointerPos);
      if (status && status.keepOpen) {
        return;
      }
      closeMotionSubmenu();
    }, wait);
  }

  function closeMotionMenu() {
    if (!motionMenu || !motionMenuOpen) {
      return;
    }
    closeMotionSubmenu();
    motionMenuOpen = false;
    motionSubmenuTrigger = null;
    activeMenuScaleSlider = null;
    activeMenuScaleValue = null;
    lastPointerPos = null;
    motionMenu.classList.add("hidden");
    if (contextMenuMain) {
      contextMenuMain.innerHTML = "";
    }
  }

  function createMenuSep() {
    const sep = document.createElement("div");
    sep.className = "motion-menu-sep";
    sep.setAttribute("role", "separator");
    return sep;
  }

  function createMenuItem(opts) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "motion-menu-item";
    btn.setAttribute("role", "menuitem");
    if (opts.action) {
      btn.setAttribute("data-action", opts.action);
    }
    if (opts.clipId) {
      btn.setAttribute("data-clip-id", opts.clipId);
    }
    if (opts.active) {
      btn.classList.add("is-active");
    }
    if (opts.danger) {
      btn.classList.add("is-danger");
    }
    if (opts.disabled) {
      btn.disabled = true;
    }

    const labelSpan = document.createElement("span");
    labelSpan.textContent = opts.label;
    btn.appendChild(labelSpan);

    if (opts.tag || opts.hasSubmenu) {
      const meta = document.createElement("span");
      meta.className = "motion-menu-item-meta";
      if (opts.tag) {
        const tagSpan = document.createElement("span");
        tagSpan.className = "motion-menu-item-tag";
        if (opts.tagClass) {
          tagSpan.classList.add(opts.tagClass);
        }
        tagSpan.textContent = opts.tag;
        meta.appendChild(tagSpan);
      }
      if (opts.hasSubmenu) {
        const arrowSpan = document.createElement("span");
        arrowSpan.className = "motion-menu-item-arrow";
        arrowSpan.textContent = "▸";
        meta.appendChild(arrowSpan);
      }
      btn.appendChild(meta);
    }

    if (typeof opts.onClick === "function" && !opts.disabled) {
      btn.addEventListener("click", opts.onClick);
    }
    if (!opts.hasSubmenu) {
      btn.addEventListener("mouseenter", (e) => {
        if (!motionSubmenuOpen) {
          return;
        }
        const pt = { x: e.clientX, y: e.clientY };
        lastPointerPos = pt;
        const status = getSubmenuHoverStatus(pt);
        if (status && status.keepOpen) {
          clearSubmenuCloseTimer();
          return;
        }
        scheduleCloseMotionSubmenu(SUBMENU_CLOSE_DELAY_MS);
      });
    }
    return btn;
  }

  function renderMotionSubmenuItems() {
    if (!motionSubmenu) {
      return;
    }
    motionSubmenu.innerHTML = "";

    const snap = animMachine && typeof animMachine.getSnapshot === "function" ? animMachine.getSnapshot() : null;
    const activeManualId = snap && snap.manual ? snap.manualClipId : null;

    // 子菜单顶部“恢复自动”项
    motionSubmenu.appendChild(
      createMenuItem({
        action: "auto",
        label: "恢复自动",
        tag: !activeManualId ? "当前" : "",
        active: !activeManualId,
        onClick() {
          if (animMachine && typeof animMachine.clearManualClip === "function") {
            animMachine.clearManualClip();
          }
          closeMotionMenu();
        },
      })
    );

    motionSubmenu.appendChild(createMenuSep());

    const items =
      animMachine && typeof animMachine.getManualMenuItems === "function"
        ? animMachine.getManualMenuItems()
        : [];

    if (!items.length) {
      const empty = document.createElement("div");
      empty.className = "motion-menu-empty";
      empty.textContent = "暂无可用动作";
      motionSubmenu.appendChild(empty);
      return;
    }

    for (let i = 0; i < items.length; i += 1) {
      const item = items[i];
      const isPlaying = activeManualId === item.id;
      motionSubmenu.appendChild(
        createMenuItem({
          clipId: item.id,
          label: item.label || item.id,
          tag: isPlaying ? "播放中" : item.loop ? "循环" : "单次",
          active: isPlaying,
          onClick() {
            if (animMachine && typeof animMachine.playClipById === "function") {
              animMachine.playClipById(item.id);
            }
            closeMotionMenu();
          },
        })
      );
    }
  }

  function positionMotionSubmenu(triggerEl) {
    if (!motionSubmenu || !contextMenuMain || !triggerEl) {
      return;
    }
    const pad = 6;
    const vw = window.innerWidth || 340;
    const vh = window.innerHeight || 420;
    motionSubmenu.style.maxWidth = `${Math.max(80, vw - pad * 2)}px`;
    motionSubmenu.style.maxHeight = `${Math.max(80, vh - pad * 2)}px`;
    motionSubmenu.style.left = `${pad}px`;
    motionSubmenu.style.top = `${pad}px`;

    const mainRect = contextMenuMain.getBoundingClientRect();
    const triggerRect = triggerEl.getBoundingClientRect();
    const subRect = motionSubmenu.getBoundingClientRect();

    const pos =
      global.PetMenuLayout && typeof global.PetMenuLayout.computeSubmenuPosition === "function"
        ? global.PetMenuLayout.computeSubmenuPosition({
            mainRect,
            triggerRect,
            subWidth: subRect.width,
            subHeight: subRect.height,
            viewportWidth: vw,
            viewportHeight: vh,
            pad,
          })
        : {
            left: Math.max(pad, Math.min(vw - subRect.width - pad, mainRect.right - 2)),
            top: Math.max(pad, Math.min(vh - subRect.height - pad, triggerRect.top - 4)),
            side: "right",
          };

    motionSubmenuSide = pos.side === "left" ? "left" : "right";
    motionSubmenu.setAttribute("data-side", motionSubmenuSide);
    motionSubmenu.style.left = `${pos.left}px`;
    motionSubmenu.style.top = `${pos.top}px`;

    if (motionSubmenuBridge) {
      const finalSubRect = motionSubmenu.getBoundingClientRect();
      const bridgeRect =
        global.PetMenuLayout && typeof global.PetMenuLayout.computeBridgeRect === "function"
          ? global.PetMenuLayout.computeBridgeRect(triggerRect, finalSubRect, motionSubmenuSide, 10)
          : null;
      if (bridgeRect && bridgeRect.width > 0 && bridgeRect.height > 0) {
        motionSubmenuBridge.style.left = `${bridgeRect.left}px`;
        motionSubmenuBridge.style.top = `${bridgeRect.top}px`;
        motionSubmenuBridge.style.width = `${bridgeRect.width}px`;
        motionSubmenuBridge.style.height = `${bridgeRect.height}px`;
        motionSubmenuBridge.classList.remove("hidden");
      } else {
        hideSubmenuBridge();
      }
    }
  }

  function renderSkillSubmenuItems() {
    if (!motionSubmenu) {
      return;
    }
    motionSubmenu.innerHTML = "";
    motionSubmenu.setAttribute("aria-label", "技能");

    const online = currentOnline && wsClient.isConnected();
    if (!registeredSkills.length) {
      const empty = document.createElement("div");
      empty.className = "motion-menu-empty";
      empty.textContent = online ? "暂无已注册技能" : "语音服务离线";
      motionSubmenu.appendChild(empty);
      return;
    }

    for (let i = 0; i < registeredSkills.length; i += 1) {
      const skill = registeredSkills[i];
      const tier = skill.tier || "read_only";
      const tierTag = !online ? "离线" : SKILL_TIER_LABELS[tier] || tier;
      const btn = createMenuItem({
        action: `skill:${skill.id}`,
        label: skill.name || skill.id,
        tag: tierTag,
        tagClass: online ? `tag-${tier}` : "",
        disabled: !online,
        onClick() {
          wsClient.runSkill(skill.id, skill.default_args || {});
          closeMotionMenu();
        },
      });
      if (skill.description) {
        btn.title = skill.description;
      }
      motionSubmenu.appendChild(btn);
    }
  }

  function openMotionSubmenu(triggerEl, pointerPoint, kind) {
    const subKind = kind === "skills" ? "skills" : "motions";
    if (!motionSubmenu || !contextMenuMain || !triggerEl || !isMotionMenuOpen()) {
      return;
    }
    clearSubmenuCloseTimer();
    if (pointerPoint && Number.isFinite(pointerPoint.x) && Number.isFinite(pointerPoint.y)) {
      lastSubmenuAnchor = { x: pointerPoint.x, y: pointerPoint.y };
      lastPointerPos = { x: pointerPoint.x, y: pointerPoint.y };
    }
    if (
      motionSubmenuOpen &&
      motionSubmenuTrigger === triggerEl &&
      activeSubmenuKind === subKind &&
      !motionSubmenu.classList.contains("hidden")
    ) {
      positionMotionSubmenu(triggerEl);
      return;
    }
    if (motionSubmenuTrigger && motionSubmenuTrigger !== triggerEl) {
      motionSubmenuTrigger.classList.remove("is-submenu-open");
      motionSubmenuTrigger.setAttribute("aria-expanded", "false");
    }
    if (subKind === "skills") {
      renderSkillSubmenuItems();
    } else {
      motionSubmenu.setAttribute("aria-label", "切换动作");
      renderMotionSubmenuItems();
    }
    motionSubmenu.classList.remove("hidden");
    motionSubmenuOpen = true;
    activeSubmenuKind = subKind;
    motionSubmenuTrigger = triggerEl;
    triggerEl.classList.add("is-submenu-open");
    triggerEl.setAttribute("aria-expanded", "true");
    positionMotionSubmenu(triggerEl);
  }

  function renderMotionMenuItems() {
    if (!contextMenuMain) {
      return;
    }
    contextMenuMain.innerHTML = "";
    closeMotionSubmenu();

    const snap = animMachine && typeof animMachine.getSnapshot === "function" ? animMachine.getSnapshot() : null;
    const activeManualId = snap && snap.manual ? snap.manualClipId : null;

    // 1. 切换动作 ▸（悬停侧边展开动作列表 + 恢复自动；点击也可展开以适配小窗/触控）
    const bindSubmenuTrigger = (triggerBtn, kind) => {
      triggerBtn.setAttribute("aria-haspopup", "menu");
      triggerBtn.setAttribute("aria-expanded", "false");
      triggerBtn.addEventListener("mouseenter", (e) => {
        openMotionSubmenu(triggerBtn, { x: e.clientX, y: e.clientY }, kind);
      });
      triggerBtn.addEventListener("mousemove", (e) => {
        lastSubmenuAnchor = { x: e.clientX, y: e.clientY };
        lastPointerPos = { x: e.clientX, y: e.clientY };
        if (!motionSubmenuOpen || activeSubmenuKind !== kind) {
          openMotionSubmenu(triggerBtn, lastPointerPos, kind);
        } else {
          clearSubmenuCloseTimer();
        }
      });
      triggerBtn.addEventListener("mouseleave", (e) => {
        const pt = { x: e.clientX, y: e.clientY };
        lastPointerPos = pt;
        const status = getSubmenuHoverStatus(pt);
        if (status && status.keepOpen) {
          clearSubmenuCloseTimer();
          return;
        }
        scheduleCloseMotionSubmenu(SUBMENU_CLOSE_DELAY_MS);
      });
    };

    const motionTrigger = createMenuItem({
      action: "motions",
      label: "切换动作",
      tag: activeManualId ? "手动" : "",
      hasSubmenu: true,
      onClick(e) {
        e.stopPropagation();
        if (motionSubmenuOpen && activeSubmenuKind === "motions") {
          closeMotionSubmenu();
        } else {
          openMotionSubmenu(motionTrigger, null, "motions");
        }
      },
    });
    bindSubmenuTrigger(motionTrigger, "motions");
    contextMenuMain.appendChild(motionTrigger);

    // 1B. 技能 ▸（悬停侧边展开已注册技能列表：expression/read_only 直接执行，sensitive 弹确认）
    const skillsTrigger = createMenuItem({
      action: "skills",
      label: "技能",
      tag: registeredSkills.length ? String(registeredSkills.length) : "",
      hasSubmenu: true,
      onClick(e) {
        e.stopPropagation();
        if (motionSubmenuOpen && activeSubmenuKind === "skills") {
          closeMotionSubmenu();
        } else {
          openMotionSubmenu(skillsTrigger, null, "skills");
        }
      },
    });
    bindSubmenuTrigger(skillsTrigger, "skills");
    contextMenuMain.appendChild(skillsTrigger);

    // 2. 停止说话（闭嘴）
    const voiceOnline = currentOnline && wsClient.isConnected();
    contextMenuMain.appendChild(
      createMenuItem({
        action: "stop-speech",
        label: "停止说话（闭嘴）",
        tag: currentState === "speaking" ? "说话中" : "Alt+Shift+S",
        disabled: !voiceOnline,
        onClick() {
          triggerStopSpeech("menu");
          closeMotionMenu();
        },
      })
    );

    // 2A. 暂停语音 / 恢复语音
    contextMenuMain.appendChild(
      createMenuItem({
        action: "toggle-voice",
        label: currentMicPaused ? "恢复语音" : "暂停语音",
        tag: !voiceOnline ? "离线" : currentMicPaused ? "已暂停" : "监听中",
        disabled: !voiceOnline,
        onClick() {
          if (wsClient.isConnected()) {
            wsClient.setMicPaused(!currentMicPaused);
          }
          closeMotionMenu();
        },
      })
    );

    // 2B. 运行模式切换（纯本地 <-> 云端大脑）
    const nextMode = currentMode === "cloud" ? "local" : "cloud";
    const canToggleMode =
      (isElectronHost && typeof host.setMode === "function") || voiceOnline;
    contextMenuMain.appendChild(
      createMenuItem({
        action: "toggle-mode",
        label: currentMode === "cloud" ? "模式: 云端大脑" : "模式: 纯本地",
        tag: currentMode === "cloud" ? "切回本地" : "切到云端",
        disabled: !canToggleMode,
        onClick() {
          currentMode = nextMode;
          renderStatusHud();
          if (isElectronHost && typeof host.setMode === "function") {
            host.setMode(nextMode);
          } else if (wsClient.isConnected()) {
            wsClient.setMode(nextMode);
          }
          showSkillToast(
            nextMode === "cloud"
              ? "已切换到云端大脑模式（正在生效）"
              : "已切换到纯本地快速模式（不连云端）",
            false
          );
          closeMotionMenu();
        },
      })
    );

    contextMenuMain.appendChild(createMenuSep());

    // 3. 大小滑块（左减右加，平滑实时缩放并持久化；点击百分比恢复 100%）
    const scaleRow = document.createElement("div");
    scaleRow.className = "scale-slider-row";
    scaleRow.setAttribute("data-action", "scale-slider-row");

    const scaleHeader = document.createElement("div");
    scaleHeader.className = "scale-slider-header";
    const scaleLabel = document.createElement("span");
    scaleLabel.textContent = "桌宠大小";
    const scaleVal = document.createElement("span");
    scaleVal.id = "menu-scale-value";
    scaleVal.className = "scale-slider-value";
    scaleVal.title = "点击恢复默认大小（100%）";
    scaleVal.textContent = `${Math.round(currentScale * 100)}%`;
    scaleVal.addEventListener("click", (e) => {
      e.stopPropagation();
      markSliderResizing();
      applyScale(1.0, true, false);
    });
    scaleHeader.appendChild(scaleLabel);
    scaleHeader.appendChild(scaleVal);

    const sliderCtrl = document.createElement("div");
    sliderCtrl.className = "scale-slider-control";
    const minusIcon = document.createElement("span");
    minusIcon.className = "scale-slider-icon scale-icon-minus";
    minusIcon.setAttribute("aria-hidden", "true");
    minusIcon.textContent = "-";

    const slider = document.createElement("input");
    slider.id = "menu-scale-slider";
    slider.type = "range";
    slider.className = "scale-slider-input";
    slider.min = String(MIN_SCALE);
    slider.max = String(MAX_SCALE);
    slider.step = "0.05";
    slider.value = String(currentScale);
    slider.setAttribute("aria-label", "调整桌宠大小");
    slider.addEventListener("pointerdown", (e) => {
      e.stopPropagation();
      markSliderResizing();
    });
    slider.addEventListener("input", (e) => {
      e.stopPropagation();
      markSliderResizing();
      applyScale(Number(slider.value), true, true);
    });
    slider.addEventListener("change", (e) => {
      e.stopPropagation();
      markSliderResizing();
      applyScale(Number(slider.value), true, false);
    });
    slider.addEventListener("dblclick", (e) => {
      e.stopPropagation();
      markSliderResizing();
      applyScale(1.0, true, false);
    });

    const plusIcon = document.createElement("span");
    plusIcon.className = "scale-slider-icon scale-icon-plus";
    plusIcon.setAttribute("aria-hidden", "true");
    plusIcon.textContent = "+";

    sliderCtrl.appendChild(minusIcon);
    sliderCtrl.appendChild(slider);
    sliderCtrl.appendChild(plusIcon);

    scaleRow.appendChild(scaleHeader);
    scaleRow.appendChild(sliderCtrl);
    contextMenuMain.appendChild(scaleRow);
    activeMenuScaleSlider = slider;
    activeMenuScaleValue = scaleVal;

    contextMenuMain.appendChild(createMenuSep());

    // 4. 穿透开/关（仅 Electron 桌面壳）
    if (isElectronHost) {
      const passLabel = currentGhostLock
        ? "穿透: 全锁"
        : currentPassthroughEnabled
          ? "穿透: 开"
          : "穿透: 关";
      contextMenuMain.appendChild(
        createMenuItem({
          action: "toggle-passthrough",
          label: passLabel,
          tag: currentGhostLock ? "点击解除" : currentPassthroughEnabled ? "点击关闭" : "点击开启",
          onClick() {
            host.togglePassthrough();
            closeMotionMenu();
          },
        })
      );
    }

    // 5. 设置（Electron 桌面壳下打开设置与引导窗口；浏览器模式占位）
    if (isElectronHost && typeof host.openSettings === "function") {
      contextMenuMain.appendChild(
        createMenuItem({
          action: "settings",
          label: "设置",
          onClick() {
            closeMotionMenu();
            host.openSettings();
          },
        })
      );
    } else {
      contextMenuMain.appendChild(
        createMenuItem({
          action: "settings",
          label: "设置",
          tag: "仅桌面端",
          disabled: true,
        })
      );
    }

    // 6. 退出（仅 Electron 桌面壳，真正退出应用）
    if (isElectronHost && typeof host.quit === "function") {
      contextMenuMain.appendChild(createMenuSep());
      contextMenuMain.appendChild(
        createMenuItem({
          action: "quit",
          label: "退出",
          danger: true,
          onClick() {
            closeMotionMenu();
            host.quit();
          },
        })
      );
    }
  }

  function clampMotionMenuPosition(clientX, clientY) {
    if (!contextMenuMain) {
      return;
    }
    const pad = 6;
    const vw = window.innerWidth || 340;
    const vh = window.innerHeight || 420;
    contextMenuMain.style.maxWidth = `${Math.max(80, vw - pad * 2)}px`;
    contextMenuMain.style.maxHeight = `${Math.max(80, vh - pad * 2)}px`;
    contextMenuMain.style.left = `${pad}px`;
    contextMenuMain.style.top = `${pad}px`;

    const rect = contextMenuMain.getBoundingClientRect();
    const pos =
      global.PetMenuLayout && typeof global.PetMenuLayout.computeMainMenuPosition === "function"
        ? global.PetMenuLayout.computeMainMenuPosition({
            clientX,
            clientY,
            menuWidth: rect.width,
            menuHeight: rect.height,
            viewportWidth: vw,
            viewportHeight: vh,
            pad,
          })
        : {
            left: Math.max(pad, Math.min(Math.max(pad, vw - rect.width - pad), Math.round(clientX))),
            top: Math.max(pad, Math.min(Math.max(pad, vh - rect.height - pad), Math.round(clientY))),
          };
    contextMenuMain.style.left = `${pos.left}px`;
    contextMenuMain.style.top = `${pos.top}px`;
  }

  function openMotionMenu(clientX, clientY) {
    if (!motionMenu || !contextMenuMain) {
      return;
    }
    renderMotionMenuItems();
    motionMenu.classList.remove("hidden");
    motionMenuOpen = true;
    clampMotionMenuPosition(clientX, clientY);
    if (typeof notifyMenuOverBody === "function") {
      notifyMenuOverBody(true);
    } else if (isElectronHost && typeof host.setOverBody === "function") {
      host.setOverBody(true);
    }
  }

  if (motionSubmenuBridge) {
    motionSubmenuBridge.addEventListener("mouseenter", (e) => {
      lastPointerPos = { x: e.clientX, y: e.clientY };
      clearSubmenuCloseTimer();
    });
    motionSubmenuBridge.addEventListener("mouseleave", (e) => {
      const pt = { x: e.clientX, y: e.clientY };
      lastPointerPos = pt;
      const status = getSubmenuHoverStatus(pt);
      if (status && status.keepOpen) {
        clearSubmenuCloseTimer();
        return;
      }
      scheduleCloseMotionSubmenu(SUBMENU_CLOSE_DELAY_MS);
    });
  }

  if (motionSubmenu) {
    motionSubmenu.addEventListener("mouseenter", (e) => {
      lastPointerPos = { x: e.clientX, y: e.clientY };
      lastSubmenuAnchor = { x: e.clientX, y: e.clientY };
      clearSubmenuCloseTimer();
    });
    motionSubmenu.addEventListener("mousemove", (e) => {
      lastPointerPos = { x: e.clientX, y: e.clientY };
      lastSubmenuAnchor = { x: e.clientX, y: e.clientY };
      clearSubmenuCloseTimer();
    });
    motionSubmenu.addEventListener("mouseleave", (e) => {
      const pt = { x: e.clientX, y: e.clientY };
      lastPointerPos = pt;
      const status = getSubmenuHoverStatus(pt);
      if (status && status.keepOpen) {
        clearSubmenuCloseTimer();
        return;
      }
      scheduleCloseMotionSubmenu(SUBMENU_CLOSE_DELAY_MS);
    });
  }

  document.addEventListener(
    "mousemove",
    (e) => {
      if (!isMotionMenuOpen() || !motionSubmenuOpen) {
        return;
      }
      const pt = { x: e.clientX, y: e.clientY };
      lastPointerPos = pt;
      const status = getSubmenuHoverStatus(pt);
      if (!status) {
        return;
      }
      if (status.inTrigger || status.inSubmenu) {
        lastSubmenuAnchor = pt;
        clearSubmenuCloseTimer();
        return;
      }
      if (status.inBridge || status.inSafeTriangle) {
        clearSubmenuCloseTimer();
        return;
      }
      scheduleCloseMotionSubmenu(SUBMENU_CLOSE_DELAY_MS);
    },
    { passive: true }
  );

  if (contextMenuMain) {
    contextMenuMain.addEventListener("mouseleave", (e) => {
      if (!motionSubmenuOpen) {
        return;
      }
      const pt = { x: e.clientX, y: e.clientY };
      lastPointerPos = pt;
      const status = getSubmenuHoverStatus(pt);
      if (status && status.keepOpen) {
        clearSubmenuCloseTimer();
        return;
      }
      scheduleCloseMotionSubmenu(SUBMENU_CLOSE_DELAY_MS);
    });
  }

  // 点击菜单外部时关闭
  document.addEventListener(
    "pointerdown",
    (e) => {
      if (!isMotionMenuOpen()) {
        return;
      }
      if (motionMenu.contains(e.target)) {
        return;
      }
      closeMotionMenu();
    },
    true
  );

  // 按 Esc 键关闭菜单/拒绝确认弹层/打断说话；Alt+Shift+S 打断说话
  window.addEventListener("keydown", (e) => {
    if (e.altKey && e.shiftKey && (e.key === "S" || e.key === "s")) {
      e.preventDefault();
      triggerStopSpeech("hotkey");
      return;
    }
    if (e.key === "Escape") {
      if (isSkillConfirmOpen()) {
        e.preventDefault();
        closeSkillConfirm(false, false);
        return;
      }
      if (isMotionMenuOpen()) {
        e.preventDefault();
        closeMotionMenu();
        return;
      }
      if (currentOnline && (currentState === "speaking" || currentState === "thinking")) {
        e.preventDefault();
        triggerStopSpeech("hotkey");
      }
    }
  });

  window.addEventListener("resize", () => {
    if (isMotionMenuOpen()) {
      if (isSliderResizing) {
        const rect = contextMenuMain ? contextMenuMain.getBoundingClientRect() : null;
        if (rect) {
          clampMotionMenuPosition(rect.left, rect.top);
        }
      } else {
        closeMotionMenu();
      }
    }
  });

  window.addEventListener("blur", () => {
    if (isMotionMenuOpen()) {
      closeMotionMenu();
    }
  });

  if (motionMenu) {
    motionMenu.addEventListener("contextmenu", (e) => {
      e.preventDefault();
    });
  }

  // =====================================================================
  // 3A. Electron 桌面透明壳交互（命中检测穿透 + 跨屏窗口拖拽）
  // =====================================================================

  function isHudInteractiveTarget(target) {
    return Boolean(target && typeof target.closest === "function" && target.closest(".hud-interactive"));
  }

  if (isElectronHost) {
    let lastOverBody = false;
    let windowDragging = false;
    let pointerDownMeta = null;
    let dragNotified = false;
    const CLICK_MOVE_PX = 5;
    const CLICK_MAX_MS = 320;

    const updateHitRegion = (clientX, clientY, target) => {
      if (windowDragging) {
        return;
      }
      const over =
        isMotionMenuOpen() ||
        isSkillConfirmOpen() ||
        isHudInteractiveTarget(target) ||
        renderer.hitTest(clientX, clientY);
      if (over !== lastOverBody) {
        lastOverBody = over;
        host.setOverBody(over);
      }
    };

    notifyMenuOverBody = (over) => {
      const next = Boolean(over);
      if (lastOverBody !== next) {
        lastOverBody = next;
      }
      host.setOverBody(next);
    };

    window.addEventListener(
      "mousemove",
      (e) => {
        updateHitRegion(e.clientX, e.clientY, e.target);
      },
      { passive: true }
    );

    window.addEventListener("mouseleave", () => {
      if (!windowDragging && !isSkillConfirmOpen() && lastOverBody) {
        lastOverBody = false;
        host.setOverBody(false);
      }
    });

    petStage.addEventListener("pointerdown", (e) => {
      if (e.button === 2) {
        return;
      }
      if (!renderer.hitTest(e.clientX, e.clientY)) {
        return;
      }
      windowDragging = true;
      dragNotified = false;
      pointerDownMeta = {
        x: e.screenX,
        y: e.screenY,
        at: Date.now(),
      };
      petStage.classList.add("dragging");
      try {
        petStage.setPointerCapture(e.pointerId);
      } catch (_err) {
        // ignore
      }
      host.startWindowDrag();
    });

    petStage.addEventListener("pointermove", (e) => {
      if (!windowDragging || dragNotified || !pointerDownMeta) {
        return;
      }
      const dist = Math.hypot(e.screenX - pointerDownMeta.x, e.screenY - pointerDownMeta.y);
      if (dist >= CLICK_MOVE_PX) {
        dragNotified = true;
        if (animMachine) {
          animMachine.setDragging(true);
        }
      }
    });

    const finishWindowDrag = (e) => {
      if (!windowDragging) {
        return;
      }
      windowDragging = false;
      petStage.classList.remove("dragging");
      if (e && typeof e.pointerId === "number") {
        try {
          petStage.releasePointerCapture(e.pointerId);
        } catch (_err) {
          // ignore
        }
      }
      host.endWindowDrag();

      const meta = pointerDownMeta;
      const wasDragging = dragNotified;
      pointerDownMeta = null;
      dragNotified = false;
      if (animMachine) {
        if (wasDragging) {
          animMachine.setDragging(false);
        } else if (
          e &&
          meta &&
          Date.now() - meta.at <= CLICK_MAX_MS &&
          Math.hypot(e.screenX - meta.x, e.screenY - meta.y) < CLICK_MOVE_PX
        ) {
          animMachine.triggerClick();
        }
      }
    };

    petStage.addEventListener("pointerup", finishWindowDrag);
    petStage.addEventListener("pointercancel", finishWindowDrag);
    window.addEventListener("blur", () => finishWindowDrag());

    window.addEventListener("contextmenu", (e) => {
      if (motionMenu && motionMenu.contains(e.target)) {
        e.preventDefault();
        return;
      }
      if (isHudInteractiveTarget(e.target) || renderer.hitTest(e.clientX, e.clientY)) {
        e.preventDefault();
        openMotionMenu(e.clientX, e.clientY);
      }
    });

    if (typeof host.onManualMotion === "function") {
      host.onManualMotion((clipId) => {
        if (!animMachine) {
          return;
        }
        closeMotionMenu();
        if (typeof clipId === "string" && clipId.trim()) {
          animMachine.playClipById(clipId.trim());
        } else {
          animMachine.clearManualClip();
        }
      });
    }

    if (typeof host.onStopSpeech === "function") {
      host.onStopSpeech((source) => {
        triggerStopSpeech(source || "hotkey");
      });
    }

    btnPassthrough.addEventListener("click", () => {
      host.togglePassthrough();
    });

    window.addEventListener(
      "wheel",
      (e) => {
        if (!e.ctrlKey) {
          return;
        }
        if (isHudInteractiveTarget(e.target) || renderer.hitTest(e.clientX, e.clientY)) {
          e.preventDefault();
          const delta = e.deltaY < 0 ? SCALE_STEP : -SCALE_STEP;
          applyScale(currentScale + delta, true);
        }
      },
      { passive: false }
    );

    host.onStateChange((st) => {
      if (!st) {
        return;
      }
      if (typeof st.scale === "number") {
        applyScale(st.scale, false);
      }
      if (typeof st.mode === "string") {
        currentMode = st.mode === "cloud" ? "cloud" : "local";
        renderStatusHud();
      }
      currentPassthroughEnabled = Boolean(st.passthroughEnabled);
      currentGhostLock = Boolean(st.ghostLock);
      document.body.classList.toggle("passthrough-off", !st.passthroughEnabled && !st.ghostLock);
      document.body.classList.toggle("ghost-locked", Boolean(st.ghostLock));
      if (st.ghostLock) {
        btnPassthrough.textContent = "全穿透锁";
        btnPassthrough.classList.add("active");
      } else if (st.passthroughEnabled) {
        btnPassthrough.textContent = "穿透:开";
        btnPassthrough.classList.add("active");
      } else {
        btnPassthrough.textContent = "穿透:关";
        btnPassthrough.classList.remove("active");
      }
    });
  } else {
    // =====================================================================
    // 3B. 平板 / 浏览器全屏模式（响应式触控拖拽 + 一键全屏 + 本地 WS 地址配置）
    // =====================================================================

    let pos = null; // { x, y } 左上角像素坐标；首次拖拽前居中，拖拽后保持自定义位置并防越界
    let dragSession = null;

    function clampPosition(x, y) {
      const vw = window.innerWidth;
      const vh = window.innerHeight;
      const rect = petContainer.getBoundingClientRect();
      const minVisible = 80;
      const minX = Math.min(0, minVisible - rect.width);
      const maxX = Math.max(0, vw - minVisible);
      const minY = 0;
      const maxY = Math.max(0, vh - minVisible);
      return {
        x: Math.max(minX, Math.min(maxX, x)),
        y: Math.max(minY, Math.min(maxY, y)),
      };
    }

    function applyContainerPos() {
      if (!pos) {
        return;
      }
      const clamped = clampPosition(pos.x, pos.y);
      pos = clamped;
      petContainer.style.transform = "none";
      petContainer.style.left = `${Math.round(pos.x)}px`;
      petContainer.style.top = `${Math.round(pos.y)}px`;
    }

    petStage.addEventListener("pointerdown", (e) => {
      if (e.button === 2) {
        return;
      }
      // 触屏允许在角色容器区域顺手拖动，鼠标点击仍按角色像素命中更精细
      if (e.pointerType === "mouse" && !renderer.hitTest(e.clientX, e.clientY)) {
        return;
      }
      e.preventDefault();
      const rect = petContainer.getBoundingClientRect();
      pos = { x: rect.left, y: rect.top };
      applyContainerPos();

      dragSession = {
        pointerId: e.pointerId,
        startX: e.clientX,
        startY: e.clientY,
        originX: pos.x,
        originY: pos.y,
        startedAt: Date.now(),
        moved: false,
      };
      petStage.classList.add("dragging");
      try {
        petStage.setPointerCapture(e.pointerId);
      } catch (_err) {
        // ignore
      }
    });

    petStage.addEventListener("pointermove", (e) => {
      if (!dragSession || e.pointerId !== dragSession.pointerId) {
        return;
      }
      e.preventDefault();
      if (!dragSession.moved && Math.hypot(e.clientX - dragSession.startX, e.clientY - dragSession.startY) >= 5) {
        dragSession.moved = true;
        if (animMachine) {
          animMachine.setDragging(true);
        }
      }
      pos = {
        x: dragSession.originX + (e.clientX - dragSession.startX),
        y: dragSession.originY + (e.clientY - dragSession.startY),
      };
      applyContainerPos();
    });

    const endTouchDrag = (e) => {
      if (!dragSession || (e && e.pointerId !== dragSession.pointerId)) {
        return;
      }
      const session = dragSession;
      petStage.classList.remove("dragging");
      try {
        petStage.releasePointerCapture(session.pointerId);
      } catch (_err) {
        // ignore
      }
      dragSession = null;
      if (animMachine) {
        if (session.moved) {
          animMachine.setDragging(false);
        } else if (Date.now() - session.startedAt <= 320) {
          animMachine.triggerClick();
        }
      }
    };

    petStage.addEventListener("pointerup", endTouchDrag);
    petStage.addEventListener("pointercancel", endTouchDrag);

    window.addEventListener("contextmenu", (e) => {
      if (motionMenu && motionMenu.contains(e.target)) {
        e.preventDefault();
        return;
      }
      if (renderer.hitTest(e.clientX, e.clientY) && !isHudInteractiveTarget(e.target)) {
        e.preventDefault();
        openMotionMenu(e.clientX, e.clientY);
      }
    });

    window.addEventListener("resize", () => {
      renderScaleControls();
      if (pos) {
        applyContainerPos();
      }
    });

    window.addEventListener(
      "wheel",
      (e) => {
        if (!e.ctrlKey) {
          return;
        }
        e.preventDefault();
        const delta = e.deltaY < 0 ? SCALE_STEP : -SCALE_STEP;
        applyScale(currentScale + delta, false);
        if (pos) {
          applyContainerPos();
        }
      },
      { passive: false }
    );

    // 平板全屏切换（兼容标准 Fullscreen API 与 WebKit 前缀）
    function isFullscreenActive() {
      return Boolean(document.fullscreenElement || document.webkitFullscreenElement);
    }

    function syncFullscreenButton() {
      btnFullscreen.textContent = isFullscreenActive() ? "退出全屏" : "全屏";
    }

    btnFullscreen.addEventListener("click", () => {
      const docEl = document.documentElement;
      if (!isFullscreenActive()) {
        const req = docEl.requestFullscreen || docEl.webkitRequestFullscreen;
        if (req) {
          Promise.resolve(req.call(docEl)).catch(() => {});
        }
      } else {
        const exit = document.exitFullscreen || document.webkitExitFullscreen;
        if (exit) {
          Promise.resolve(exit.call(document)).catch(() => {});
        }
      }
    });

    document.addEventListener("fullscreenchange", syncFullscreenButton);
    document.addEventListener("webkitfullscreenchange", syncFullscreenButton);

    // 平板局域网语音服务地址设置弹窗
    function closeWsDialog() {
      wsDialog.classList.add("hidden");
      wsError.textContent = "";
    }

    btnWsConfig.addEventListener("click", () => {
      wsInput.value = wsClient.getUrl();
      wsError.textContent = "";
      wsDialog.classList.remove("hidden");
      wsInput.focus();
    });

    btnWsCancel.addEventListener("click", closeWsDialog);

    btnWsReset.addEventListener("click", () => {
      wsInput.value = wsClient.resetDefaultUrl();
      closeWsDialog();
    });

    wsForm.addEventListener("submit", (e) => {
      e.preventDefault();
      const res = wsClient.setCustomUrl(wsInput.value);
      if (!res.ok) {
        wsError.textContent = res.reason || "地址不合法";
        return;
      }
      closeWsDialog();
    });
  }
})(window);
