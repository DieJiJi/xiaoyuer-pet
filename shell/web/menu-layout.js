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

  function clamp(value, min, max) {
    if (max < min) {
      return min;
    }
    return Math.max(min, Math.min(max, value));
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
   * - 优先展开在主菜单右侧；
   * - 当右侧空间不足且左侧可用空间足够或更宽敞时，自动翻转至左侧；
   * - 在极小窗口下保证子菜单始终完整钳制在视口内，不溢出裁切。
   */
  function computeSubmenuPosition(opts) {
    const mainRect = (opts && opts.mainRect) || { left: 0, right: 0, top: 0, bottom: 0 };
    const triggerRect = (opts && opts.triggerRect) || mainRect;
    const subWidth = Math.max(0, Number(opts && opts.subWidth) || 0);
    const subHeight = Math.max(0, Number(opts && opts.subHeight) || 0);
    const viewportWidth = Math.max(80, Number(opts && opts.viewportWidth) || 340);
    const viewportHeight = Math.max(80, Number(opts && opts.viewportHeight) || 420);
    const pad = Math.max(0, Number(opts && opts.pad) || 6);
    const overlap = Number.isFinite(Number(opts && opts.overlap)) ? Number(opts.overlap) : 2;

    const maxWidth = Math.max(80, viewportWidth - pad * 2);
    const maxHeight = Math.max(80, viewportHeight - pad * 2);
    const effW = Math.min(subWidth, maxWidth);
    const effH = Math.min(subHeight, maxHeight);

    const spaceRight = viewportWidth - mainRect.right - pad + overlap;
    const spaceLeft = mainRect.left - pad + overlap;

    let side = "right";
    let rawLeft = mainRect.right - overlap;

    if (spaceRight >= effW) {
      side = "right";
      rawLeft = mainRect.right - overlap;
    } else if (spaceLeft >= effW || spaceLeft > spaceRight) {
      side = "left";
      rawLeft = mainRect.left - effW + overlap;
    } else {
      side = "right";
      rawLeft = mainRect.right - overlap;
    }

    const left = Math.round(clamp(rawLeft, pad, viewportWidth - effW - pad));
    const top = Math.round(clamp(triggerRect.top - 4, pad, viewportHeight - effH - pad));

    return {
      left,
      top,
      side,
      maxWidth: Math.round(maxWidth),
      maxHeight: Math.round(maxHeight),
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
    computeMainMenuPosition,
    computeSubmenuPosition,
    isPointInRect,
    isPointInTriangle,
    buildSafeTriangle,
    computeBridgeRect,
    shouldKeepSubmenuOpen,
  };
});
