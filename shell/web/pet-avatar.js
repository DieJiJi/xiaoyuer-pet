/**
 * pet-avatar.js
 * 小鱼儿桌宠 鲸鱼娘 PNG 情绪渲染器（保留标准渲染器接口、情绪切换、呼吸动画、离线样式、像素级命中检测）。
 *
 * 特点：
 * - 零 Electron API、零远程 URL，在 Electron 透明壳与平板浏览器中完全一致。
 * - 使用 shell/web/assets/ 下的透明背景 PNG 美术素材按情绪切换：
 *   calm / sleepy / offline -> ./assets/calm.png（正面全身）
 *   happy / excited         -> ./assets/happy.png（高清微笑特写）
 *   sad                     -> ./assets/sad.png（委屈表情特写）
 * - 已禁用圆形嘴部叠加动画，仅保留情绪图片切换与 CSS 呼吸动画。
 * - 离线态保留降饱和滤镜、慢速呼吸与右上角离线云朵斜杠微标记。
 * - 图片加载后提取 70x80 真实像素 Alpha 命中掩码，供桌面透明壳精确点击穿透。
 */
(function (global) {
  "use strict";

  const EMOTIONS = ["happy", "sleepy", "calm", "excited", "sad", "shy"];
  const DEFAULT_EMOTION = "calm";

  const MASK_W = 70;
  const MASK_H = 80;

  // 各情绪对应的本地透明 PNG 素材及嘴部归一化锚点（x/y 为图片宽高比例，w 为嘴宽比例）
  const EMOTION_ASSETS = {
    calm: {
      src: "./assets/calm.png",
      fallbackW: 349,
      fallbackH: 334,
      mouth: { x: 0.388, y: 0.548, w: 0.068 },
    },
    happy: {
      src: "./assets/happy.png",
      fallbackW: 308,
      fallbackH: 260,
      mouth: { x: 0.480, y: 0.785, w: 0.088 },
    },
    excited: {
      src: "./assets/happy.png",
      fallbackW: 308,
      fallbackH: 260,
      mouth: { x: 0.480, y: 0.785, w: 0.088 },
    },
    sad: {
      src: "./assets/sad.png",
      fallbackW: 116,
      fallbackH: 114,
      mouth: { x: 0.495, y: 0.745, w: 0.092 },
    },
    sleepy: {
      src: "./assets/calm.png",
      fallbackW: 349,
      fallbackH: 334,
      mouth: { x: 0.388, y: 0.548, w: 0.068 },
    },
    shy: {
      src: "./assets/happy.png",
      fallbackW: 308,
      fallbackH: 260,
      mouth: { x: 0.480, y: 0.785, w: 0.088 },
    },
    offline: {
      src: "./assets/calm.png",
      fallbackW: 349,
      fallbackH: 334,
      mouth: { x: 0.388, y: 0.548, w: 0.068 },
    },
  };

  function normalizeEmotion(emotion) {
    if (typeof emotion === "string") {
      const key = emotion.trim().toLowerCase();
      if (EMOTIONS.indexOf(key) !== -1) {
        return key;
      }
    }
    return DEFAULT_EMOTION;
  }

  /**
   * 从已加载的图片提取 70x80 Alpha 命中掩码。
   */
  function extractAlphaMask(img) {
    try {
      const canvas = document.createElement("canvas");
      canvas.width = MASK_W;
      canvas.height = MASK_H;
      const ctx = canvas.getContext("2d", { willReadFrequently: true });
      if (!ctx) {
        return null;
      }
      ctx.clearRect(0, 0, MASK_W, MASK_H);
      ctx.drawImage(img, 0, 0, MASK_W, MASK_H);
      const data = ctx.getImageData(0, 0, MASK_W, MASK_H).data;
      const mask = new Uint8Array(MASK_W * MASK_H);
      for (let i = 0; i < MASK_W * MASK_H; i += 1) {
        mask[i] = data[i * 4 + 3];
      }
      return mask;
    } catch (_err) {
      return null;
    }
  }

  function createOfflineBadgeCanvas() {
    const canvas = document.createElement("canvas");
    canvas.width = 40;
    canvas.height = 32;
    canvas.className = "pet-offline-canvas";
    const ctx = canvas.getContext("2d");
    if (ctx) {
      ctx.lineJoin = "round";
      ctx.lineCap = "round";
      ctx.fillStyle = "#b0bec5";
      ctx.strokeStyle = "#455a64";
      ctx.lineWidth = 2.4;
      ctx.beginPath();
      ctx.arc(13, 19, 7, Math.PI * 0.5, Math.PI * 1.55);
      ctx.arc(21, 14, 8.5, Math.PI * 1.0, Math.PI * 1.95);
      ctx.arc(29, 19, 6.2, Math.PI * 1.4, Math.PI * 0.5);
      ctx.closePath();
      ctx.fill();
      ctx.stroke();

      ctx.strokeStyle = "#ef5350";
      ctx.lineWidth = 3;
      ctx.beginPath();
      ctx.moveTo(8, 26);
      ctx.lineTo(32, 7);
      ctx.stroke();
    }
    return canvas;
  }

  /**
   * 创建鲸鱼娘渲染器（支持透明 WebM 动作包双槽 crossfade 播放，无可用片段时自动优雅回退 PNG 情绪图；
   * 保留 createPlaceholderRenderer 名称以兼容既有调用与测试契约）。
   */
  function createPlaceholderRenderer() {
    const maskCache = Object.create(null);
    const loadedImgs = Object.create(null);

    let stageEl = null;
    let figureEl = null;
    let imgEl = null;
    let videoLayerEl = null;
    let videoSlots = [];
    let activeSlotIdx = -1;
    let activeClipId = null;
    let pendingLoadToken = 0;
    let offlineBadgeEl = null;

    let currentEmotion = DEFAULT_EMOTION;
    let isOnline = false;
    let renderMode = "png";
    let motionCallbacks = {
      onClipEnded: null,
      onClipFailed: null,
    };

    // 复用 1x1 离屏 canvas 对 WebM 视频帧做透明像素采样
    let videoHitCanvas = null;
    let videoHitCtx = null;

    function getActiveSpec() {
      const key = isOnline ? currentEmotion : "offline";
      return EMOTION_ASSETS[key] || EMOTION_ASSETS.calm;
    }

    function preloadAsset(src) {
      if (loadedImgs[src]) {
        return;
      }
      const probe = new Image();
      probe.decoding = "async";
      probe.onload = () => {
        const mask = extractAlphaMask(probe);
        if (mask) {
          maskCache[src] = mask;
        }
      };
      probe.src = src;
      loadedImgs[src] = probe;
    }

    // 预加载全部去重后的本地 PNG 资源
    Object.keys(EMOTION_ASSETS).forEach((k) => {
      preloadAsset(EMOTION_ASSETS[k].src);
    });

    function clearVideoSlot(video) {
      if (!video) {
        return;
      }
      video.classList.remove("is-active");
      try {
        video.pause();
      } catch (_err) {
        // ignore
      }
      video.removeAttribute("src");
      video.removeAttribute("data-clip-id");
      try {
        video.load();
      } catch (_err) {
        // ignore
      }
    }

    function fallbackToPng() {
      pendingLoadToken += 1;
      activeClipId = null;
      activeSlotIdx = -1;
      renderMode = "png";
      if (figureEl) {
        figureEl.classList.remove("mode-webm");
        figureEl.setAttribute("data-render-mode", "png");
      }
      for (let i = 0; i < videoSlots.length; i += 1) {
        clearVideoSlot(videoSlots[i]);
      }
    }

    function createVideoSlot(slotIdx) {
      const video = document.createElement("video");
      video.className = "pet-video-slot";
      video.muted = true;
      video.autoplay = true;
      video.playsInline = true;
      video.setAttribute("playsinline", "");
      video.setAttribute("muted", "");
      video.setAttribute("autoplay", "");
      video.preload = "auto";
      video.draggable = false;
      video.setAttribute("data-slot", String(slotIdx));
      video.addEventListener("ended", () => {
        const cid = video.getAttribute("data-clip-id");
        if (cid && slotIdx === activeSlotIdx && typeof motionCallbacks.onClipEnded === "function") {
          motionCallbacks.onClipEnded(cid);
        }
      });
      return video;
    }

    function applySprite() {
      if (!imgEl || !figureEl) {
        return;
      }
      const variant = isOnline ? currentEmotion : "offline";
      const spec = getActiveSpec();

      if (imgEl.getAttribute("data-src-key") !== spec.src) {
        imgEl.setAttribute("data-src-key", spec.src);
        imgEl.src = spec.src;
      }
      imgEl.setAttribute("data-frame", `${variant}:closed`);
      figureEl.setAttribute("data-variant", variant);
      figureEl.setAttribute("data-online", String(isOnline));
      figureEl.setAttribute("data-render-mode", renderMode);

      if (offlineBadgeEl) {
        offlineBadgeEl.classList.toggle("visible", !isOnline);
      }
    }

    function sampleVideoHit(video, clientX, clientY) {
      if (!video || video.readyState < 2 || !video.videoWidth || !video.videoHeight) {
        return null;
      }
      const rect = video.getBoundingClientRect();
      if (
        rect.width <= 0 ||
        rect.height <= 0 ||
        clientX < rect.left ||
        clientX > rect.right ||
        clientY < rect.top ||
        clientY > rect.bottom
      ) {
        return false;
      }
      const scale = Math.min(rect.width / video.videoWidth, rect.height / video.videoHeight);
      const drawW = video.videoWidth * scale;
      const drawH = video.videoHeight * scale;
      const offX = rect.left + (rect.width - drawW) / 2;
      const offY = rect.top + (rect.height - drawH) / 2;
      const nx = (clientX - offX) / drawW;
      const ny = (clientY - offY) / drawH;
      if (nx < 0 || nx >= 1 || ny < 0 || ny >= 1) {
        return false;
      }
      try {
        if (!videoHitCanvas) {
          videoHitCanvas = document.createElement("canvas");
          videoHitCanvas.width = 1;
          videoHitCanvas.height = 1;
          videoHitCtx = videoHitCanvas.getContext("2d", { willReadFrequently: true });
        }
        if (!videoHitCtx) {
          return true;
        }
        const sx = Math.min(video.videoWidth - 1, Math.floor(nx * video.videoWidth));
        const sy = Math.min(video.videoHeight - 1, Math.floor(ny * video.videoHeight));
        videoHitCtx.clearRect(0, 0, 1, 1);
        videoHitCtx.drawImage(video, sx, sy, 1, 1, 0, 0, 1, 1);
        const alpha = videoHitCtx.getImageData(0, 0, 1, 1).data[3];
        return alpha > 24;
      } catch (_err) {
        return true;
      }
    }

    return {
      mount(container) {
        stageEl = container;
        stageEl.innerHTML = "";

        figureEl = document.createElement("div");
        figureEl.className = "pet-figure";

        imgEl = document.createElement("img");
        imgEl.id = "pet-sprite";
        imgEl.alt = "小鱼儿";
        imgEl.draggable = false;
        imgEl.addEventListener("load", () => {
          const srcKey = imgEl.getAttribute("data-src-key");
          if (srcKey && !maskCache[srcKey]) {
            const mask = extractAlphaMask(imgEl);
            if (mask) {
              maskCache[srcKey] = mask;
            }
          }
        });
        imgEl.addEventListener("error", () => {
          // 若某个情绪素材加载异常，自动回退到 calm.png
          if (imgEl.getAttribute("data-src-key") !== EMOTION_ASSETS.calm.src) {
            imgEl.setAttribute("data-src-key", EMOTION_ASSETS.calm.src);
            imgEl.src = EMOTION_ASSETS.calm.src;
          }
        });

        videoLayerEl = document.createElement("div");
        videoLayerEl.className = "pet-video-layer";
        videoLayerEl.setAttribute("aria-hidden", "true");
        videoSlots = [createVideoSlot(0), createVideoSlot(1)];
        videoLayerEl.appendChild(videoSlots[0]);
        videoLayerEl.appendChild(videoSlots[1]);

        offlineBadgeEl = document.createElement("div");
        offlineBadgeEl.id = "pet-offline-badge";
        offlineBadgeEl.className = "pet-offline-badge";
        offlineBadgeEl.setAttribute("aria-hidden", "true");
        offlineBadgeEl.appendChild(createOfflineBadgeCanvas());

        figureEl.appendChild(imgEl);
        figureEl.appendChild(videoLayerEl);
        figureEl.appendChild(offlineBadgeEl);
        stageEl.appendChild(figureEl);

        applySprite();
      },

      setMotionCallbacks(callbacks) {
        motionCallbacks = {
          onClipEnded: callbacks && typeof callbacks.onClipEnded === "function" ? callbacks.onClipEnded : null,
          onClipFailed: callbacks && typeof callbacks.onClipFailed === "function" ? callbacks.onClipFailed : null,
        };
      },

      applyMotionDecision(decision) {
        if (!figureEl || !videoSlots.length) {
          return;
        }
        const isDisabled = Boolean(decision && decision.motionDisabled);
        figureEl.classList.toggle("motion-disabled", isDisabled);
        figureEl.setAttribute("data-motion-disabled", String(isDisabled));
        if (isDisabled || !decision || !decision.clip || decision.fallback === "png") {
          fallbackToPng();
          return;
        }

        const clip = decision.clip;
        const shouldLoop = typeof decision.loop === "boolean" ? decision.loop : Boolean(clip.loop);
        const crossfadeMs =
          typeof decision.crossfadeMs === "number" && decision.crossfadeMs >= 0
            ? decision.crossfadeMs
            : 220;
        figureEl.style.setProperty("--pet-crossfade-ms", `${crossfadeMs}ms`);

        // 仅切换当前动作的循环状态时原地更新，避免闪烁重播
        if (
          decision.reason === "manual_loop_toggle" &&
          renderMode === "webm" &&
          activeClipId === clip.id &&
          activeSlotIdx >= 0 &&
          videoSlots[activeSlotIdx]
        ) {
          videoSlots[activeSlotIdx].loop = shouldLoop;
          return;
        }

        // 相同循环片段已在播放时无需重新加载（手动选择时允许重播）
        if (
          renderMode === "webm" &&
          activeClipId === clip.id &&
          activeSlotIdx >= 0 &&
          videoSlots[activeSlotIdx] &&
          !videoSlots[activeSlotIdx].paused &&
          decision.reason !== "manual_select"
        ) {
          videoSlots[activeSlotIdx].loop = shouldLoop;
          return;
        }

        const nextSlotIdx = activeSlotIdx === 0 ? 1 : 0;
        const prevSlotIdx = activeSlotIdx;
        const nextVideo = videoSlots[nextSlotIdx];
        const prevVideo = prevSlotIdx >= 0 ? videoSlots[prevSlotIdx] : null;
        const token = ++pendingLoadToken;

        const handleFailure = () => {
          if (token !== pendingLoadToken) {
            return;
          }
          clearVideoSlot(nextVideo);
          if (renderMode !== "webm") {
            fallbackToPng();
          }
          if (typeof motionCallbacks.onClipFailed === "function") {
            motionCallbacks.onClipFailed(clip.id);
          }
        };

        const handleReady = () => {
          if (token !== pendingLoadToken) {
            return;
          }
          nextVideo.oncanplay = null;
          nextVideo.onerror = null;

          const playPromise = nextVideo.play();
          const activate = () => {
            if (token !== pendingLoadToken) {
              return;
            }
            activeSlotIdx = nextSlotIdx;
            activeClipId = clip.id;
            renderMode = "webm";
            figureEl.classList.add("mode-webm");
            figureEl.setAttribute("data-render-mode", "webm");
            figureEl.setAttribute("data-clip-id", clip.id);
            nextVideo.classList.add("is-active");
            if (prevVideo && prevVideo !== nextVideo) {
              prevVideo.classList.remove("is-active");
              setTimeout(() => {
                if (activeSlotIdx !== prevSlotIdx) {
                  try {
                    prevVideo.pause();
                  } catch (_err) {
                    // ignore
                  }
                }
              }, crossfadeMs + 60);
            }
          };

          if (playPromise && typeof playPromise.then === "function") {
            playPromise.then(activate).catch(handleFailure);
          } else {
            activate();
          }
        };

        nextVideo.oncanplay = handleReady;
        nextVideo.onerror = handleFailure;
        nextVideo.loop = shouldLoop;
        nextVideo.setAttribute("data-clip-id", clip.id);
        nextVideo.src = clip.url;
        try {
          nextVideo.load();
        } catch (_err) {
          handleFailure();
        }
      },

      getRenderMode() {
        return renderMode;
      },

      setEmotion(emotion) {
        const next = normalizeEmotion(emotion);
        if (next !== currentEmotion) {
          currentEmotion = next;
          applySprite();
        }
        return currentEmotion;
      },

      setMouthLevel(_level) {
        // 已禁用圆形嘴部叠加动画；保留接口兼容调用方
      },

      setOnline(online) {
        const next = Boolean(online);
        if (next !== isOnline) {
          isOnline = next;
          applySprite();
        }
      },

      /**
       * 像素级命中检测：判断视口坐标 (clientX, clientY) 是否落在桌宠实体像素上。
       */
      hitTest(clientX, clientY) {
        if (renderMode === "webm" && activeSlotIdx >= 0 && videoSlots[activeSlotIdx]) {
          const videoHit = sampleVideoHit(videoSlots[activeSlotIdx], clientX, clientY);
          if (videoHit !== null) {
            return videoHit;
          }
        }
        if (!imgEl) {
          return false;
        }
        const rect = imgEl.getBoundingClientRect();
        if (
          rect.width <= 0 ||
          rect.height <= 0 ||
          clientX < rect.left ||
          clientX > rect.right ||
          clientY < rect.top ||
          clientY > rect.bottom
        ) {
          return false;
        }
        const spec = getActiveSpec();
        const natW = imgEl.naturalWidth || spec.fallbackW;
        const natH = imgEl.naturalHeight || spec.fallbackH;
        const scale = Math.min(rect.width / natW, rect.height / natH);
        const drawW = natW * scale;
        const drawH = natH * scale;
        const offX = rect.left + (rect.width - drawW) / 2;
        const offY = rect.top + (rect.height - drawH) / 2;
        const nx = (clientX - offX) / drawW;
        const ny = (clientY - offY) / drawH;
        if (nx < 0 || nx >= 1 || ny < 0 || ny >= 1) {
          return false;
        }
        const mask = maskCache[spec.src];
        if (!mask) {
          // 掩码未就绪时退回到绘制边界框内命中
          return true;
        }
        const mx = Math.min(MASK_W - 1, Math.floor(nx * MASK_W));
        const my = Math.min(MASK_H - 1, Math.floor(ny * MASK_H));
        return mask[my * MASK_W + mx] > 24;
      },

      destroy() {
        fallbackToPng();
        if (stageEl) {
          stageEl.innerHTML = "";
        }
        figureEl = null;
        imgEl = null;
        videoLayerEl = null;
        videoSlots = [];
        offlineBadgeEl = null;
        stageEl = null;
      },
    };
  }

  global.PetAvatar = {
    EMOTIONS,
    DEFAULT_EMOTION,
    normalizeEmotion,
    createPlaceholderRenderer,
  };
})(window);
