/**
 * menu-layout.js
 * 右键主菜单与悬停侧边子菜单的纯定位计算模块（支持浏览器与 Node 单测双环境）。
 * 负责视口钳制、靠边自动翻转方向（左/右）以及小窗口下防溢出布局。
 */
(function (root, factory) {
  const api = factory();
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  root.PetMenuLayout = api;
})(typeof globalThis !== "undefined" ? globalThis : window, function () {
  "use strict";

  const MENU_MIN_VIEWPORT_WIDTH = 420;
  const MENU_MIN_VIEWPORT_HEIGHT = 400;

  function clamp(value, min, max) {
    if (max < min) {
      return min;
    }
    return Math.max(min, Math.min(max, value));
  }

  /**
   * 计算菜单打开时所需的独立透明画布窗口边界（与桌宠缩放 scale 完全解耦）：
   * - 无论桌宠缩小到 0.5x (170x210) 还是放大到 2.0x，菜单可用视口至少达到 minWidth x minHeight；
   * - 优先向桌宠右侧与下方扩展；若靠近屏幕右/下边缘则自动向左/向上扩展（边缘翻转）；
   * - 返回 petOffset，使桌宠 DOM 在画布扩展期间保持原屏幕坐标与原缩放尺寸纹丝不动。
   */
  function computeMenuCanvasBounds(opts) {
    const pet = (opts && opts.petBounds) || { x: 0, y: 0, width: 340, height: 420 };
    const workArea = (opts && opts.workArea) || { x: 0, y: 0, width: 1920, height: 1080 };
    const minWidth = Math.max(260, Number(opts && opts.minWidth) || MENU_MIN_VIEWPORT_WIDTH);
    const minHeight = Math.max(240, Number(opts && opts.minHeight) || MENU_MIN_VIEWPORT_HEIGHT);

    const petX = Math.round(Number(pet.x) || 0);
    const petY = Math.round(Number(pet.y) || 0);
    const petW = Math.max(1, Math.round(Number(pet.width) || 1));
    const petH = Math.max(1, Math.round(Number(pet.height) || 1));

    const waX = Math.round(Number(workArea.x) || 0);
    const waY = Math.round(Number(workArea.y) || 0);
    const waW = Math.max(petW, Math.round(Number(workArea.width) || 1920));
    const waH = Math.max(petH, Math.round(Number(workArea.height) || 1080));

    const targetW = Math.min(waW, Math.max(petW, minWidth));
    const targetH = Math.min(waH, Math.max(petH, minHeight));
    const expanded = targetW > petW || targetH > petH;

    if (!expanded) {
      return {
        expanded: false,
        canvasBounds: { x: petX, y: petY, width: petW, height: petH },
        petOffset: { x: 0, y: 0, width: petW, height: petH },
        expandSideX: "none",
        expandSideY: "none",
      };
    }

    // 水平方向：优先向右扩展（pet 在左侧）；右侧放不下则边缘翻转向左扩展（pet 在右侧）
    let canvasX = petX;
    let expandSideX = "right";
    if (petX + targetW > waX + waW) {
      canvasX = petX + petW - targetW;
      expandSideX = "left";
    }
    canvasX = Math.round(clamp(canvasX, waX, waX + waW - targetW));
    // 保证 pet 完整位于画布内
    if (canvasX > petX) {
      canvasX = petX;
    } else if (canvasX + targetW < petX + petW) {
      canvasX = petX + petW - targetW;
    }

    // 纵向：优先向下扩展；下方放不下则向上扩展
    let canvasY = petY;
    let expandSideY = "down";
    if (petY + targetH > waY + waH) {
      canvasY = petY + petH - targetH;
      expandSideY = "up";
    }
    canvasY = Math.round(clamp(canvasY, waY, waY + waH - targetH));
    if (canvasY > petY) {
      canvasY = petY;
    } else if (canvasY + targetH < petY + petH) {
      canvasY = petY + petH - targetH;
    }

    return {
      expanded: true,
      canvasBounds: { x: canvasX, y: canvasY, width: targetW, height: targetH },
      petOffset: {
        x: petX - canvasX,
        y: petY - canvasY,
        width: petW,
        height: petH,
      },
      expandSideX,
      expandSideY,
    };
  }

  /**
   * 计算主菜单在视口内的安全坐标与最大尺寸。
   */
  function computeMainMenuPosition(opts) {
    const clientX = Number(opts && opts.clientX) || 0;
    const clientY = Number(opts && opts.clientY) || 0;
    const menuWidth = Math.max(0, Number(opts && opts.menuWidth) || 0);
    const menuHeight = Math.max(0, Number(opts && opts.menuHeight) || 0);
    const viewportWidth = Math.max(80, Number(opts && opts.viewportWidth) || 340);
    const viewportHeight = Math.max(80, Number(opts && opts.viewportHeight) || 420);
    const pad = Math.max(0, Number(opts && opts.pad) || 6);

    const maxWidth = Math.max(80, viewportWidth - pad * 2);
    const maxHeight = Math.max(80, viewportHeight - pad * 2);
    const effW = Math.min(menuWidth, maxWidth);
    const effH = Math.min(menuHeight, maxHeight);

    const left = Math.round(clamp(clientX, pad, viewportWidth - effW - pad));
    const top = Math.round(clamp(clientY, pad, viewportHeight - effH - pad));

    return {
      left,
      top,
      maxWidth: Math.round(maxWidth),
      maxHeight: Math.round(maxHeight),
    };
  }

  /**
   * 计算侧边悬停子菜单的位置与展开方向：
   * - 默认使用正间距 gap（默认 4px）独立并排显示，不与主菜单重叠/合并；
   * - 优先展开在主菜单右侧；右侧净空间不足时边缘自动翻转至左侧；
   * - 若当前位置两侧单边都放不下但视口足够容纳主菜单+间距+子菜单并排，返回 adjustedMainLeft 平移主菜单以彻底避免覆盖；
   * - 若视口偏窄但侧边净空间仍 >= minSubWidth，则把主菜单贴边并压缩子菜单 maxWidth，依然零覆盖；
   * - 仅在极端超窄窗口（如 0.5x 170x210）物理上无法并排时，退回到视口内安全钳制。
   */
  function computeSubmenuPosition(opts) {
    const mainRect = (opts && opts.mainRect) || { left: 0, right: 0, top: 0, bottom: 0 };
    const triggerRect = (opts && opts.triggerRect) || mainRect;
    const subWidth = Math.max(0, Number(opts && opts.subWidth) || 0);
    const subHeight = Math.max(0, Number(opts && opts.subHeight) || 0);
    const viewportWidth = Math.max(80, Number(opts && opts.viewportWidth) || 340);
    const viewportHeight = Math.max(80, Number(opts && opts.viewportHeight) || 420);
    const pad = Math.max(0, Number(opts && opts.pad) || 6);
    const gap = Number.isFinite(Number(opts && opts.gap))
      ? Math.max(0, Number(opts.gap))
      : Number.isFinite(Number(opts && opts.overlap))
        ? -Number(opts.overlap)
        : 4;
    const minSubWidth = Math.max(72, Number(opts && opts.minSubWidth) || 96);

    const availTotal = Math.max(80, viewportWidth - pad * 2);
    const maxHeight = Math.max(80, viewportHeight - pad * 2);
    const mainW = Math.max(0, Number(mainRect.right) - Number(mainRect.left));
    const effW = Math.min(subWidth, availTotal);
    const effH = Math.min(subHeight, maxHeight);

    const spaceRight = Math.max(0, viewportWidth - pad - (Number(mainRect.right) + gap));
    const spaceLeft = Math.max(0, Number(mainRect.left) - gap - pad);

    let side = "right";
    let left = Math.round(Number(mainRect.right) + gap);
    let maxWidth = Math.round(availTotal);
    let adjustedMainLeft = null;
    let overlapsMain = false;

    if (spaceRight >= effW) {
      side = "right";
      left = Math.round(Number(mainRect.right) + gap);
      maxWidth = Math.round(Math.max(effW, spaceRight));
    } else if (spaceLeft >= effW) {
      side = "left";
      left = Math.round(Number(mainRect.left) - gap - effW);
      maxWidth = Math.round(Math.max(effW, spaceLeft));
    } else if (mainW + gap + effW <= availTotal) {
      // 当前位置居中导致单侧放不下，但视口总宽足够并排 -> 平移主菜单彻底杜绝覆盖
      if (spaceLeft > spaceRight) {
        side = "left";
        adjustedMainLeft = Math.round(
          clamp(pad + effW + gap, pad, viewportWidth - pad - mainW)
        );
        left = Math.round(adjustedMainLeft - gap - effW);
        maxWidth = Math.round(Math.max(effW, adjustedMainLeft - gap - pad));
      } else {
        side = "right";
        adjustedMainLeft = Math.round(
          clamp(viewportWidth - pad - effW - gap - mainW, pad, viewportWidth - pad - mainW)
        );
        left = Math.round(adjustedMainLeft + mainW + gap);
        maxWidth = Math.round(Math.max(effW, viewportWidth - pad - left));
      }
    } else if (availTotal - mainW - gap >= minSubWidth) {
      // 视口偏窄但仍可在侧边保留可读宽度 -> 主菜单贴边 + 压缩子菜单 maxWidth，仍零覆盖
      const sideAvail = Math.floor(availTotal - mainW - gap);
      if (spaceLeft > spaceRight) {
        side = "left";
        adjustedMainLeft = Math.round(viewportWidth - pad - mainW);
        left = Math.round(adjustedMainLeft - gap - sideAvail);
        maxWidth = sideAvail;
      } else {
        side = "right";
        adjustedMainLeft = Math.round(pad);
        left = Math.round(adjustedMainLeft + mainW + gap);
        maxWidth = sideAvail;
      }
    } else {
      // 极端超窄窗口（如 0.5x 170px 宽），物理上无法并排 -> 钳制在视口内保证不溢出
      side = spaceLeft > spaceRight ? "left" : "right";
      const rawLeft =
        side === "left"
          ? Number(mainRect.left) - gap - effW
          : Number(mainRect.right) + gap;
      left = Math.round(clamp(rawLeft, pad, viewportWidth - effW - pad));
      maxWidth = Math.round(availTotal);
      overlapsMain = true;
    }

    const top = Math.round(clamp(Number(triggerRect.top) - 4, pad, viewportHeight - effH - pad));

    return {
      left,
      top,
      side,
      maxWidth,
      maxHeight: Math.round(maxHeight),
      adjustedMainLeft,
      overlapsMain,
    };
  }

  /**
   * 判断点是否位于矩形内（支持可选外扩容差 pad）。
   */
  function isPointInRect(point, rect, pad) {
    if (!point || !rect) {
      return false;
    }
    const p = Math.max(0, Number(pad) || 0);
    const x = Number(point.x);
    const y = Number(point.y);
    if (!Number.isFinite(x) || !Number.isFinite(y)) {
      return false;
    }
    return (
      x >= Number(rect.left) - p &&
      x <= Number(rect.right) + p &&
      y >= Number(rect.top) - p &&
      y <= Number(rect.bottom) + p
    );
  }

  /**
   * 叉积符号法判断点 p 是否位于三角形 (a, b, c) 内（包含边界）。
   */
  function isPointInTriangle(p, a, b, c) {
    if (!p || !a || !b || !c) {
      return false;
    }
    const px = Number(p.x);
    const py = Number(p.y);
    if (!Number.isFinite(px) || !Number.isFinite(py)) {
      return false;
    }
    function sign(x1, y1, x2, y2, x3, y3) {
      return (x1 - x3) * (y2 - y3) - (x2 - x3) * (y1 - y3);
    }
    const d1 = sign(px, py, a.x, a.y, b.x, b.y);
    const d2 = sign(px, py, b.x, b.y, c.x, c.y);
    const d3 = sign(px, py, c.x, c.y, a.x, a.y);

    const hasNeg = d1 < -1e-6 || d2 < -1e-6 || d3 < -1e-6;
    const hasPos = d1 > 1e-6 || d2 > 1e-6 || d3 > 1e-6;
    if (Math.abs(d1) <= 1e-6 && Math.abs(d2) <= 1e-6 && Math.abs(d3) <= 1e-6) {
      return false;
    }
    return !(hasNeg && hasPos);
  }

  /**
   * 构建父菜单项向子菜单斜向移动的安全三角区（aim zone）。
   * 同时支持向右展开和向左翻转展开。
   */
  function buildSafeTriangle(originPoint, submenuRect, side, margin) {
    if (!originPoint || !submenuRect) {
      return null;
    }
    const m = Math.max(0, Number.isFinite(Number(margin)) ? Number(margin) : 10);
    const ox = Number(originPoint.x);
    const oy = Number(originPoint.y);
    if (!Number.isFinite(ox) || !Number.isFinite(oy)) {
      return null;
    }
    const edgeX = side === "left" ? Number(submenuRect.right) : Number(submenuRect.left);
    return {
      a: { x: ox, y: oy },
      b: { x: edgeX, y: Number(submenuRect.top) - m },
      c: { x: edgeX, y: Number(submenuRect.bottom) + m },
    };
  }

  /**
   * 计算连接父菜单项与子菜单之间的透明悬停桥接矩形（hover bridge）。
   * 覆盖接缝重叠处及上下轻微错位，防止鼠标穿过时误触发关闭或窗口穿透。
   */
  function computeBridgeRect(triggerRect, submenuRect, side, extraPad) {
    if (!triggerRect || !submenuRect) {
      return null;
    }
    const pad = Math.max(0, Number.isFinite(Number(extraPad)) ? Number(extraPad) : 10);
    let edgeA;
    let edgeB;
    if (side === "left") {
      edgeA = Number(submenuRect.right);
      edgeB = Number(triggerRect.left);
    } else {
      edgeA = Number(triggerRect.right);
      edgeB = Number(submenuRect.left);
    }
    const left = Math.round(Math.min(edgeA, edgeB) - pad);
    const right = Math.round(Math.max(edgeA, edgeB) + pad);
    const topRaw = Math.min(Number(triggerRect.top), Number(submenuRect.top)) - pad;
    const bottomRaw = Math.max(Number(triggerRect.bottom), Number(submenuRect.bottom)) + pad;
    const top = Math.round(Math.max(Number(submenuRect.top) - pad, topRaw));
    const bottom = Math.round(Math.min(Number(submenuRect.bottom) + pad, bottomRaw));
    return {
      left,
      top,
      right,
      bottom,
      width: Math.max(0, right - left),
      height: Math.max(0, bottom - top),
    };
  }

  /**
   * 综合判断当前鼠标位置是否位于主菜单、子菜单、桥接区或斜向安全三角区内。
   * - inSafeZone（子菜单 / 触发项 / 桥接区 / 安全三角区）：应立即取消关闭定时器并保持打开；
   * - inMain / inUnion：仍位于菜单与子菜单并集内（可配合 300-400ms 悬停意图延迟）。
   */
  function shouldKeepSubmenuOpen(opts) {
    const point = opts && opts.point;
    const mainRect = opts && opts.mainRect;
    const triggerRect = opts && opts.triggerRect;
    const submenuRect = opts && opts.submenuRect;
    const side = (opts && opts.side) === "left" ? "left" : "right";
    const anchorPoint = opts && opts.anchorPoint;
    const unionPad = Number.isFinite(Number(opts && opts.unionPad)) ? Number(opts.unionPad) : 2;
    const bridgePad = Number.isFinite(Number(opts && opts.bridgePad)) ? Number(opts.bridgePad) : 10;
    const triangleMargin = Number.isFinite(Number(opts && opts.triangleMargin))
      ? Number(opts.triangleMargin)
      : 10;

    const inSubmenu = isPointInRect(point, submenuRect, unionPad);
    const inTrigger = isPointInRect(point, triggerRect, unionPad);
    const bridgeRect = computeBridgeRect(triggerRect, submenuRect, side, bridgePad);
    const inBridge = isPointInRect(point, bridgeRect, 0);
    const tri = buildSafeTriangle(anchorPoint, submenuRect, side, triangleMargin);
    const inSafeTriangle = tri ? isPointInTriangle(point, tri.a, tri.b, tri.c) : false;
    const inMain = isPointInRect(point, mainRect, unionPad);

    const inSafeZone = inSubmenu || inTrigger || inBridge || inSafeTriangle;
    const inUnion = inMain || inSubmenu || inBridge;

    return {
      keepOpen: inSafeZone,
      inSubmenu,
      inTrigger,
      inBridge,
      inSafeTriangle,
      inMain,
      inUnion,
      bridgeRect,
    };
  }

  return {
    MENU_MIN_VIEWPORT_WIDTH,
    MENU_MIN_VIEWPORT_HEIGHT,
    computeMenuCanvasBounds,
    computeMainMenuPosition,
    computeSubmenuPosition,
    isPointInRect,
    isPointInTriangle,
    buildSafeTriangle,
    computeBridgeRect,
    shouldKeepSubmenuOpen,
  };
});
