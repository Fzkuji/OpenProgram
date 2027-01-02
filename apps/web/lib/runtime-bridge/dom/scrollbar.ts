/**
 * Overlay scrollbars. TS port of the legacy
 * `public/js/shared/scrollbar.js`.
 *
 * Native scrollbars are hidden on every element (app/styles/base/
 * scrollbar.css) — macOS Chromium flashes them whenever the pointer
 * enters a scrollable box, so a still pane lit up under a resting cursor.
 * In their place a floating thumb is drawn on top of the content: it takes
 * no layout width, so content extends edge to edge, and it shows only
 * while the box actually scrolls (or while the thumb is held), then fades.
 *
 * A box gets its thumbs the first time it scrolls — a capture-phase scroll
 * listener on the document sees every element's scroll — and drops them
 * once it leaves the DOM. `initOverlayScrollbars()` is called once by
 * AppShell on mount.
 *
 * The thumb lives on <body>, so it paints in the layer of its box: the
 * z-index of the box's outermost layered ancestor (a dialog, a popover, a
 * drawer), or the sticky layer for a box in the page. Being later in the
 * document than that layer, it sits on top of it, and anything floating
 * above that layer — a menu or submenu open over a scrolling transcript —
 * covers it. A box that carries `data-scrollbar-layer="content"` keeps its
 * thumb in the content layer instead (`.overlay-thumb-content`,
 * base/scrollbar.css): above its rows, under a control floating on its
 * edge such as the width handle on the Agents page's divider.
 */

import { afterNextPaint } from "../../nav/after-paint.ts";
import { onViewportMotionSettle, viewportMoving } from "../../tabs/canvas/rail-motion.ts";

const FADE_DELAY = 900;
const MIN_THUMB = 32;
// A scroll this soon after resize, warm reveal, or DOM swap (without recent user input)
// is content settling, not someone scrolling.
const RESIZE_SCROLL_MS = 200;
const INPUT_EVENTS = ["wheel", "touchstart", "touchmove", "pointerdown"] as const;

type Axis = "y" | "x";

const installed = new Map<Element, () => void>();
const pausedForMotion = new Set<() => void>();
let motionSubscribed = false;
let sweepDeferredForMotion = false;
let resizeMeasureDeferred = false;
let scheduleSweepFn: (() => void) | null = null;

const layoutMoving = (): boolean => viewportMoving();

function flushResizeMeasures(): void {
  installed.forEach((_dispose, el) => {
    if (el instanceof HTMLElement && !isHiddenBox(el)) {
      el.dispatchEvent(new Event("overlay-scrollbar:measure"));
    }
  });
}

function parentAcrossShadow(node: Node): HTMLElement | null {
  if (node.parentElement) return node.parentElement;
  const parent = node.parentNode;
  if (parent && typeof parent === "object" && "host" in parent) {
    const host = (parent as ShadowRoot).host;
    if (host && host.nodeType === 1) return host as HTMLElement;
  }
  return null;
}

/** Zero-layout-cost check for disconnected, shadow-hosted, or hidden /
 *  `content-visibility: hidden` panes (including collapsed rails and inactive
 *  `.right-view` tabs) so background tabs never force Blink to lay out skipped
 *  subtrees. */
export function isHiddenBox(el: HTMLElement): boolean {
  if ("isConnected" in el && !el.isConnected) return true;
  let rightView: string | null = null;
  for (let node: HTMLElement | null = el; node && node !== document.body; node = parentAcrossShadow(node)) {
    const has = (a: string) => node!.hasAttribute?.(a);
    if (has("data-file-pane-hidden") || has("data-rail-hidden") || (has("data-hidden") && node.getAttribute?.("data-hidden") !== "false") || has("hidden") || has("inert") || node.getAttribute?.("aria-hidden") === "true") {
      return true;
    }
    const s = node.style;
    if (s && (s.display === "none" || s.contentVisibility === "hidden")) return true;
    const classes = node.classList;
    if (classes) {
      if (rightView === null && classes.contains("right-view")) {
        rightView = node.getAttribute?.("data-view") ?? null;
      } else if (rightView !== null && classes.contains("right-sidebar")) {
        const activeView = node.getAttribute?.("data-view");
        if (activeView && activeView !== rightView) return true;
      }
    }
  }
  return false;
}

function ensureMotionFlush(): void {
  if (motionSubscribed) return;
  motionSubscribed = true;
  onViewportMotionSettle(() => {
    if (layoutMoving()) return;
    if (pausedForMotion.size > 0) {
      const due = [...pausedForMotion];
      pausedForMotion.clear();
      for (const flush of due) flush();
    }
    if (resizeMeasureDeferred) {
      resizeMeasureDeferred = false;
      flushResizeMeasures();
    }
    if (sweepDeferredForMotion) {
      sweepDeferredForMotion = false;
      scheduleSweepFn?.();
    }
  });
}

interface TrackCache { top: number; bottom: number; right: number; topInset: number; bottomInset: number }

/** The vertical thumb runs down the container's right edge. When that edge
 *  is a rounded card's (a canvas pane, the centre column), the track stops
 *  short of the card's corners, so the thumb never pokes out past them. */
function track(el: HTMLElement, r: DOMRect, cache?: { current: TrackCache | null }): { top: number; height: number } {
  const c = cache?.current;
  if (c && c.top === r.top && c.bottom === r.bottom && c.right === r.right) {
    return { top: r.top + c.topInset, height: Math.max(0, r.height - c.topInset - c.bottomInset) };
  }
  let topInset = 0, bottomInset = 0;
  for (let node = parentAcrossShadow(el), d = 0; node && d < 6; node = parentAcrossShadow(node), d++) {
    const s = getComputedStyle(node);
    const tr = parseFloat(s.borderTopRightRadius) || 0, br = parseFloat(s.borderBottomRightRadius) || 0;
    if (!tr && !br) continue;
    const box = node.getBoundingClientRect();
    if (Math.abs(box.right - r.right) > 8) break;
    topInset = Math.max(0, tr - (r.top - box.top));
    bottomInset = Math.max(0, br - (box.bottom - r.bottom));
    break;
  }
  if (cache) cache.current = { top: r.top, bottom: r.bottom, right: r.right, topInset, bottomInset };
  return { top: r.top + topInset, height: Math.max(0, r.height - topInset - bottomInset) };
}

/** The z-index of the root-level layer ``el`` sits in: that of its
 *  outermost ancestor whose z-index applies (positioned, or a flex or grid
 *  item), or null for a box in the page itself. */
export function layerOf(el: HTMLElement): number | null {
  let layer: number | null = null;
  for (let node: HTMLElement | null = el; node && node !== document.body; node = parentAcrossShadow(node)) {
    const style = getComputedStyle(node);
    const z = parseInt(style.zIndex, 10);
    if (Number.isNaN(z)) continue;
    const parentEl = parentAcrossShadow(node);
    const parent = parentEl ? getComputedStyle(parentEl).display : "";
    const applies = style.position !== "static" || /flex|grid/.test(parent);
    if (applies) layer = z;
  }
  return layer;
}

interface ScrollMetrics {
  client: number;
  full: number;
  scroll: number;
}

/** One axis's thumb: where it sits, how long it is, and how a drag along
 *  it maps to the box's scroll offset. */
interface AxisModel {
  readMetrics(): ScrollMetrics;
  overflows(getRect?: () => DOMRect, metrics?: ScrollMetrics): boolean;
  /** Track start, length, thumb length and distance on the other axis. */
  lane(getRect?: () => DOMRect, metrics?: ScrollMetrics): { start: number; length: number; thumb: number; cross: number };
  scroll: number;
  maxScroll(metrics?: ScrollMetrics): number;
  place(thumb: HTMLDivElement, start: number, length: number, cross: number): void;
  pointer(e: MouseEvent): number;
}

function axisModel(el: HTMLElement, axis: Axis, trackCache?: { current: TrackCache | null }): AxisModel {
  const isY = axis === "y";
  const size = (lane: number, c: number, s: number) => Math.min(lane, Math.max(MIN_THUMB, lane * (c / s)));
  const rectOf = (g?: () => DOMRect) => g?.() ?? el.getBoundingClientRect();
  const readMetrics = (): ScrollMetrics => ({
    client: isY ? el.clientHeight : el.clientWidth,
    full: isY ? el.scrollHeight : el.scrollWidth,
    scroll: isY ? el.scrollTop : el.scrollLeft,
  });
  return {
    readMetrics,
    overflows: (g, m = readMetrics()) => m.full > m.client + 1 && (isY ? rectOf(g).height : rectOf(g).width) > 0,
    lane(g, m = readMetrics()) {
      const r = rectOf(g);
      if (isY) {
        const t = track(el, r, trackCache);
        return { start: t.top, length: t.height, thumb: size(t.height, m.client, m.full), cross: window.innerWidth - r.right + 2 };
      }
      const len = Math.max(0, r.width - 4);
      return { start: r.left + 2, length: len, thumb: size(len, m.client, m.full), cross: r.bottom - 8 };
    },
    get scroll() { return isY ? el.scrollTop : el.scrollLeft; },
    set scroll(v: number) { if (isY) el.scrollTop = v; else el.scrollLeft = v; },
    maxScroll: (m = readMetrics()) => m.full - m.client,
    place(thumb, start, length, cross) {
      const scale = length / MIN_THUMB;
      const rad = `calc(var(--radius-sm) / ${scale || 1})`;
      thumb.style.transform = isY
        ? `translate(${-cross}px, ${start}px) scaleY(${scale})`
        : `translate(${start}px, ${cross}px) scaleX(${scale})`;
      thumb.style.borderRadius = isY ? `var(--radius-sm) / ${rad}` : `${rad} / var(--radius-sm)`;
    },
    pointer: (e) => (isY ? e.clientY : e.clientX),
  };
}

/** A thumb for one axis of ``el``. The element is made on first need, so a
 *  box that never overflows sideways carries no horizontal thumb. */
function axisThumb(el: HTMLElement, axis: Axis, eager: boolean, trackCache: { current: TrackCache | null }) {
  const model = axisModel(el, axis, trackCache);
  let thumb: HTMLDivElement | null = null;
  let fadeTimer: ReturnType<typeof setTimeout> | null = null;
  let dragging = false;
  let dragStart = 0;
  let dragStartScroll = 0;

  function make(): HTMLDivElement {
    if (thumb) return thumb;
    const t = document.createElement("div");
    t.className = axis === "y" ? "overlay-thumb" : "overlay-thumb overlay-thumb-x";
    if (el.dataset.scrollbarLayer === "content") t.classList.add("overlay-thumb-content");
    t.style.display = "none";
    // Keep one fixed box. Moving or resizing it via layout would force
    // the next frame reader (such as the message rail) to lay it out.
    // place() scales only the long axis and counter-scales its radius.
    t.style.top = "0px";
    t.style.transformOrigin = "top left";
    if (axis === "y") {
      t.style.height = MIN_THUMB + "px";
    } else {
      t.style.left = "0px";
      t.style.width = MIN_THUMB + "px";
    }
    // The thumb lives on <body>, outside any menu or dialog layer. Radix's
    // dismiss listener on document would read a press on it as a press
    // outside and close the menu or dialog being scrolled.
    t.addEventListener("pointerdown", (e) => e.stopPropagation());
    t.addEventListener("mousedown", (e) => {
      if (e.button !== 0 || !model.overflows()) return;
      dragging = true;
      dragStart = model.pointer(e);
      dragStartScroll = model.scroll;
      t.classList.add("dragging", "visible");
      e.preventDefault();
    });
    // Only a shown thumb takes the pointer (base/scrollbar.css); resting
    // on it holds it while the box is grabbed or about to be.
    t.addEventListener("mouseenter", () => {
      if (fadeTimer) clearTimeout(fadeTimer);
    });
    t.addEventListener("mouseleave", () => {
      if (dragging) return;
      fadeLater();
    });
    document.body.appendChild(t);
    thumb = t;
    return t;
  }
  if (eager) make();

  function hide(): void {
    if (!thumb || dragging || thumb.matches(":hover")) return;
    thumb.classList.remove("visible");
  }
  function fadeLater(): void {
    if (fadeTimer) clearTimeout(fadeTimer);
    fadeTimer = setTimeout(hide, FADE_DELAY);
  }

  return {
    get visible() { return !!thumb?.classList.contains("visible"); },
    hideNow(): void {
      if (fadeTimer) { clearTimeout(fadeTimer); fadeTimer = null; }
      if (thumb) {
        thumb.classList.remove("visible");
        thumb.style.display = "none";
      }
    },
    measure(getRect?: () => DOMRect): (reveal: boolean) => void {
      const metrics = model.readMetrics();
      if (!model.overflows(getRect, metrics)) {
        return () => { if (thumb) thumb.style.display = "none"; };
      }
      const lane = model.lane(getRect, metrics);
      const max = model.maxScroll(metrics);
      const ratio = max > 0 ? metrics.scroll / max : 0;
      // The layer is read when the thumb is placed hidden or comes back
      // into view, not on every frame of a scroll: walking the ancestors'
      // computed styles per frame is wasted work for a box that stays put.
      const content = thumb ? thumb.classList.contains("overlay-thumb-content") : el.dataset.scrollbarLayer === "content";
      const layer = !content && !thumb?.classList.contains("visible") ? layerOf(el) : undefined;
      return (reveal) => {
        const t = make();
        model.place(t, lane.start + ratio * (lane.length - lane.thumb), lane.thumb, lane.cross);
        if (layer !== undefined) t.style.zIndex = layer === null ? "" : String(layer);
        t.style.display = "";
        if (reveal) {
          t.classList.add("visible");
          fadeLater();
        }
      };
    },
    move(e: MouseEvent): void {
      if (!dragging || !model.overflows()) return;
      const lane = model.lane();
      const room = lane.length - lane.thumb;
      if (room <= 0) return;
      model.scroll = dragStartScroll + ((model.pointer(e) - dragStart) / room) * model.maxScroll();
    },
    end(): void {
      if (!dragging) return;
      dragging = false;
      thumb?.classList.remove("dragging");
      fadeLater();
    },
    dispose(): void {
      if (fadeTimer) clearTimeout(fadeTimer);
      thumb?.remove();
    },
  };
}

function install(el: HTMLElement, axes: Axis[], scrolling = false): () => void {
  const existing = installed.get(el);
  if (existing) return existing;
  el.classList.add("scroll-overlay");

  const trackCache: { current: TrackCache | null } = { current: null };
  const thumbs = axes.map((axis, i) => axisThumb(el, axis, i === 0, trackCache));
  let reveal = false;
  let idleTimer: ReturnType<typeof setTimeout> | null = null;
  let cancelPostPaint: (() => void) | null = null;
  let boxZero = false;
  let wasHidden = false;
  let disposed = false;

  const clearPending = () => {
    if (idleTimer) { clearTimeout(idleTimer); idleTimer = null; }
    if (cancelPostPaint) { cancelPostPaint(); cancelPostPaint = null; }
  };

  const hideThumbs = () => {
    clearPending();
    reveal = false;
    wasHidden = true;
    trackCache.current = null;
    thumbs.forEach((t) => t.hideNow());
  };

  function measureNow(shown: boolean): void {
    if (disposed) return;
    if (boxZero || isHiddenBox(el)) {
      hideThumbs();
      return;
    }
    if (layoutMoving()) { resizedAt = performance.now(); ensureMotionFlush(); pausedForMotion.add(flushMotion); return; }
    if (!thumbs.some((t) => t.visible)) trackCache.current = null;
    let rect: DOMRect | null = null;
    const getRect = () => (rect ??= el.getBoundingClientRect());
    const placements = thumbs.map((t) => t.measure(getRect));
    for (const place of placements) place(shown);
  }

  const runMeasure = () => { const shown = reveal; reveal = false; measureNow(shown); };
  function frame(show: boolean): void {
    reveal = reveal || show;
    if (disposed) return;
    if (boxZero || isHiddenBox(el)) { hideThumbs(); return; }
    // Schedule measurements post-paint (afterNextPaint) rather than pre-paint
    // rAF so virtualized scrollers (e.g. @pierre/trees Shadow DOM) finish their
    // scroll-driven DOM updates and normal Blink layout before we read
    // scrollHeight/clientHeight/getBoundingClientRect (0ms forced layout).
    if (cancelPostPaint) return;
    cancelPostPaint = afterNextPaint(() => { cancelPostPaint = null; runMeasure(); });
  }

  const flushMotion = () => { if (!disposed) schedule(false); };

  function schedule(show: boolean): void {
    if (boxZero || isHiddenBox(el)) { hideThumbs(); return; }
    if (layoutMoving()) {
      resizedAt = performance.now();
      clearPending();
      ensureMotionFlush();
      pausedForMotion.add(flushMotion);
      return;
    }
    if (show || thumbs.some((t) => t.visible)) {
      if (idleTimer) { clearTimeout(idleTimer); idleTimer = null; }
      frame(show);
      return;
    }
    if (idleTimer) clearTimeout(idleTimer);
    idleTimer = setTimeout(() => { idleTimer = null; frame(false); }, 120);
  }

  // Only a scroll reveals the thumb (macOS style): entering the box,
  // resizing it or the window, and content changes just re-measure it. A
  // resize re-wraps the text and so moves the offset too, once a frame
  // through a whole sidebar drag; those scrolls measure, they do not reveal.
  let size = "";
  let boxSize = "";
  let resizedAt = -Infinity;
  let mutatedAt = -Infinity;
  let userInputAt = -Infinity;
  const markUserInput = () => { userInputAt = performance.now(); };
  const onScroll = () => {
    const now = performance.now();
    schedule(now - userInputAt <= 300 || (now - resizedAt > RESIZE_SCROLL_MS && now - mutatedAt > 120));
  };
  const onMeasure = () => schedule(false);
  const onMutation = () => {
    if (boxZero || !thumbs.some((t) => t.visible)) { mutatedAt = performance.now(); return; }
    if (cancelPostPaint) return;
    schedule(false);
  };
  const onResize = (entries?: ResizeObserverEntry[]) => {
    trackCache.current = null;
    if (isHiddenBox(el)) { hideThumbs(); return; }
    const rect = entries?.[entries.length - 1]?.contentRect;
    if (typeof rect?.width === "number" && typeof rect?.height === "number") {
      if (rect.width <= 0 || rect.height <= 0) { boxZero = true; hideThumbs(); return; }
      boxZero = false;
      const next = `${Math.round(rect.width)}x${Math.round(rect.height)}`;
      if (wasHidden) { wasHidden = false; resizedAt = performance.now(); }
      if (boxSize === next) return;
      if (boxSize) resizedAt = performance.now();
      boxSize = next;
    } else if (!layoutMoving()) {
      wasHidden = false;
      const next = `${el.clientWidth}x${el.clientHeight}`;
      if (next !== size) { size = next; resizedAt = performance.now(); }
    }
    onMeasure();
  };
  el.addEventListener("scroll", onScroll, { passive: true });
  for (const ev of INPUT_EVENTS) el.addEventListener(ev, markUserInput, { passive: true });
  el.addEventListener("overlay-scrollbar:measure", onMeasure);

  const resize = typeof ResizeObserver !== "undefined" ? new ResizeObserver(onResize) : null;
  resize?.observe(el);
  const mutations = typeof MutationObserver !== "undefined" ? new MutationObserver(onMutation) : null;
  mutations?.observe(el, { childList: true, subtree: true });

  const onDragMove = (e: MouseEvent) => thumbs.forEach((t) => t.move(e));
  const onDragEnd = () => thumbs.forEach((t) => t.end());
  window.addEventListener("mousemove", onDragMove);
  window.addEventListener("mouseup", onDragEnd);

  schedule(scrolling);
  const dispose = () => {
    if (disposed) return;
    disposed = true;
    pausedForMotion.delete(flushMotion);
    clearPending();
    installed.delete(el);
    el.classList.remove("scroll-overlay");
    el.removeEventListener("scroll", onScroll);
    for (const ev of INPUT_EVENTS) el.removeEventListener(ev, markUserInput);
    el.removeEventListener("overlay-scrollbar:measure", onMeasure);
    resize?.disconnect();
    mutations?.disconnect();
    window.removeEventListener("mousemove", onDragMove);
    window.removeEventListener("mouseup", onDragEnd);
    thumbs.forEach((t) => t.dispose());
  };
  installed.set(el, dispose);
  return dispose;
}

/** The overlay thumb on a scroller the document's listener cannot see,
 *  such as one inside a shadow root. The caller hides that scroller's
 *  native vertical bar; the returned function removes the thumb. */
export function attachOverlayScrollbar(el: HTMLElement): () => void {
  return install(el, ["y"]);
}

let started = false;

export function initOverlayScrollbars(): void {
  if (started) return;
  started = true;
  // Every element's scroll passes the document in the capture phase, so
  // the first real scroll of any box installs its thumbs and shows them.
  document.addEventListener("scroll", (e) => {
    const el = e.target;
    if (!(el instanceof HTMLElement) || installed.has(el) || isHiddenBox(el) || el.dataset.scrollbar === "none" || el.closest("[data-canvas-ghost], .phone-app")) return;
    install(el, ["y", "x"], !layoutMoving() && !document.querySelector('.rail-resize-handle[data-resizing="true"]'));
  }, { capture: true, passive: true });
  // A box that left the DOM takes its thumbs with it. rAF-coalesced so a
  // burst of React commits costs one pass, and deferred while a rail or pane moves.
  if (typeof MutationObserver !== "undefined") {
    let sweepPending = false;
    const scheduleSweep = () => {
      if (sweepPending || installed.size === 0) return;
      sweepPending = true;
      requestAnimationFrame(() => {
        sweepPending = false;
        installed.forEach((dispose, el) => { if (!el.isConnected) dispose(); });
      });
    };
    scheduleSweepFn = scheduleSweep;
    new MutationObserver(() => {
      if (installed.size === 0) return;
      if (layoutMoving()) {
        sweepDeferredForMotion = true;
        ensureMotionFlush();
        return;
      }
      scheduleSweep();
    }).observe(document.documentElement, { childList: true, subtree: true });
  }
  // Subscribe before adding our window resize listener so rail-motion marks
  // windowResizing() true first and mid-resize dispatches defer until settle.
  ensureMotionFlush();
  window.addEventListener("resize", () => {
    if (installed.size === 0) return;
    if (layoutMoving()) {
      resizeMeasureDeferred = true;
      return;
    }
    flushResizeMeasures();
  }, { passive: true });
}
