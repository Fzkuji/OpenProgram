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
import { canvasPanesMoving, onCanvasMotionChange } from "../../tabs/canvas/canvas-motion.ts";
import { onRailMotionChange, railsMoving } from "../../tabs/canvas/rail-motion.ts";

const FADE_DELAY = 900;
const MIN_THUMB = 32;
// A scroll this soon after the box changed size is the content settling at
// its new size, not someone scrolling.
const RESIZE_SCROLL_MS = 200;

type Axis = "y" | "x";

const installed = new Map<Element, () => void>();
const pausedForMotion = new Set<() => void>();
let motionSubscribed = false;
let sweepDeferredForMotion = false;
let scheduleSweepFn: (() => void) | null = null;

const layoutMoving = (): boolean => railsMoving() || canvasPanesMoving();

/** Zero-layout-cost check for disconnected or hidden/content-visibility:hidden
 *  panes so background tabs never force Blink to lay out skipped subtrees. */
function isHiddenBox(el: HTMLElement): boolean {
  if (!el.isConnected) return true;
  if (el.closest?.('[data-file-pane-hidden], [data-rail-hidden], [hidden], [aria-hidden="true"], [inert]')) {
    return true;
  }
  for (let node: HTMLElement | null = el; node && node !== document.body; node = node.parentElement) {
    const s = node.style;
    if (s && (s.display === "none" || s.contentVisibility === "hidden")) return true;
  }
  return false;
}

function ensureMotionFlush(): void {
  if (motionSubscribed) return;
  motionSubscribed = true;
  const onMotionEnd = () => {
    if (layoutMoving()) return;
    if (pausedForMotion.size > 0) {
      const due = [...pausedForMotion];
      pausedForMotion.clear();
      for (const flush of due) flush();
    }
    if (sweepDeferredForMotion) {
      sweepDeferredForMotion = false;
      scheduleSweepFn?.();
    }
  };
  onRailMotionChange(onMotionEnd);
  onCanvasMotionChange(onMotionEnd);
}

/** The vertical thumb runs down the container's right edge. When that edge
 *  is a rounded card's (a canvas pane, the centre column), the track stops
 *  short of the card's corners, so the thumb never pokes out past them. */
function track(el: HTMLElement, rect: DOMRect): { top: number; height: number } {
  let topInset = 0, bottomInset = 0;
  for (let node = el.parentElement, depth = 0; node && depth < 6; node = node.parentElement, depth++) {
    const style = getComputedStyle(node);
    const tr = parseFloat(style.borderTopRightRadius) || 0;
    const br = parseFloat(style.borderBottomRightRadius) || 0;
    if (!tr && !br) continue;
    const box = node.getBoundingClientRect();
    if (Math.abs(box.right - rect.right) > 8) break;
    topInset = Math.max(0, tr - (rect.top - box.top));
    bottomInset = Math.max(0, br - (box.bottom - rect.bottom));
    break;
  }
  return { top: rect.top + topInset, height: Math.max(0, rect.height - topInset - bottomInset) };
}

/** The z-index of the root-level layer ``el`` sits in: that of its
 *  outermost ancestor whose z-index applies (positioned, or a flex or grid
 *  item), or null for a box in the page itself. */
export function layerOf(el: HTMLElement): number | null {
  let layer: number | null = null;
  for (let node: HTMLElement | null = el; node && node !== document.body; node = node.parentElement) {
    const style = getComputedStyle(node);
    const z = parseInt(style.zIndex, 10);
    if (Number.isNaN(z)) continue;
    const parent = node.parentElement ? getComputedStyle(node.parentElement).display : "";
    const applies = style.position !== "static" || /flex|grid/.test(parent);
    if (applies) layer = z;
  }
  return layer;
}

/** One axis's thumb: where it sits, how long it is, and how a drag along
 *  it maps to the box's scroll offset. */
interface AxisModel {
  overflows(): boolean;
  /** Track start, length, thumb length and distance on the other axis. */
  lane(): { start: number; length: number; thumb: number; cross: number };
  scroll: number;
  maxScroll(): number;
  place(thumb: HTMLDivElement, start: number, length: number, cross: number): void;
  pointer(e: MouseEvent): number;
}

function axisModel(el: HTMLElement, axis: Axis): AxisModel {
  const size = (lane: number, client: number, scroll: number) =>
    Math.min(lane, Math.max(MIN_THUMB, lane * (client / scroll)));
  if (axis === "y") {
    return {
      overflows: () => el.scrollHeight > el.clientHeight + 1 && el.getBoundingClientRect().height > 0,
      lane() {
        const rect = el.getBoundingClientRect();
        const t = track(el, rect);
        return { start: t.top, length: t.height, thumb: size(t.height, el.clientHeight, el.scrollHeight),
          cross: window.innerWidth - rect.right + 2 };
      },
      get scroll() { return el.scrollTop; },
      set scroll(v: number) { el.scrollTop = v; },
      maxScroll: () => el.scrollHeight - el.clientHeight,
      place(thumb, start, length, cross) {
        const scale = length / MIN_THUMB;
        thumb.style.transform = `translate(${-cross}px, ${start}px) scaleY(${scale})`;
        thumb.style.borderRadius = `var(--radius-sm) / calc(var(--radius-sm) / ${scale || 1})`;
      },
      pointer: (e) => e.clientY,
    };
  }
  return {
    overflows: () => el.scrollWidth > el.clientWidth + 1 && el.getBoundingClientRect().width > 0,
    lane() {
      const rect = el.getBoundingClientRect();
      return { start: rect.left + 2, length: Math.max(0, rect.width - 4),
        thumb: size(Math.max(0, rect.width - 4), el.clientWidth, el.scrollWidth), cross: rect.bottom - 8 };
    },
    get scroll() { return el.scrollLeft; },
    set scroll(v: number) { el.scrollLeft = v; },
    maxScroll: () => el.scrollWidth - el.clientWidth,
    place(thumb, start, length, cross) {
      const scale = length / MIN_THUMB;
      thumb.style.transform = `translate(${start}px, ${cross}px) scaleX(${scale})`;
      thumb.style.borderRadius = `calc(var(--radius-sm) / ${scale || 1}) / var(--radius-sm)`;
    },
    pointer: (e) => e.clientX,
  };
}

/** A thumb for one axis of ``el``. The element is made on first need, so a
 *  box that never overflows sideways carries no horizontal thumb. */
function axisThumb(el: HTMLElement, axis: Axis, eager: boolean) {
  const model = axisModel(el, axis);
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
    measure(): (reveal: boolean) => void {
      if (!model.overflows()) {
        return () => { if (thumb) thumb.style.display = "none"; };
      }
      const lane = model.lane();
      const max = model.maxScroll();
      const ratio = max > 0 ? model.scroll / max : 0;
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

  const thumbs = axes.map((axis, i) => axisThumb(el, axis, i === 0));
  let rafPending = false;
  let reveal = false;
  let idleTimer: ReturnType<typeof setTimeout> | null = null;
  let cancelPostPaint: (() => void) | null = null;
  let frameId = 0;
  let boxZero = false;
  let disposed = false;

  const clearPending = () => {
    if (idleTimer) { clearTimeout(idleTimer); idleTimer = null; }
    if (rafPending) { cancelAnimationFrame(frameId); rafPending = false; }
    if (cancelPostPaint) { cancelPostPaint(); cancelPostPaint = null; }
  };

  const hideThumbs = () => {
    clearPending();
    reveal = false;
    thumbs.forEach((t) => t.hideNow());
  };

  function measureNow(shown: boolean): void {
    if (disposed) return;
    if (boxZero || isHiddenBox(el)) {
      thumbs.forEach((t) => t.hideNow());
      return;
    }
    if (layoutMoving()) {
      resizedAt = performance.now();
      ensureMotionFlush();
      pausedForMotion.add(flushMotion);
      return;
    }
    // Moving one thumb dirties layout for the next axis's overflow check.
    const placements = thumbs.map((t) => t.measure());
    for (const place of placements) place(shown);
  }

  function frame(show: boolean): void {
    reveal = reveal || show;
    if (disposed) return;
    if (boxZero || isHiddenBox(el)) {
      hideThumbs();
      return;
    }
    const active = reveal || thumbs.some((t) => t.visible);
    if (!active) {
      // Hidden thumb (opacity: 0, pointer-events: none): run post-paint once
      // Blink's layout tree is already clean so tab switches incur 0 forced layout.
      if (rafPending || cancelPostPaint) return;
      cancelPostPaint = afterNextPaint(() => {
        cancelPostPaint = null;
        const shown = reveal;
        reveal = false;
        measureNow(shown);
      });
      return;
    }
    if (cancelPostPaint) { cancelPostPaint(); cancelPostPaint = null; }
    if (rafPending) return;
    rafPending = true;
    frameId = requestAnimationFrame(() => {
      rafPending = false;
      const shown = reveal;
      reveal = false;
      measureNow(shown);
    });
  }

  const flushMotion = () => {
    if (disposed) return;
    schedule(false);
  };

  function schedule(show: boolean): void {
    if (boxZero || isHiddenBox(el)) {
      hideThumbs();
      return;
    }
    // While a sidebar or canvas pane is opening, closing, or being dragged,
    // every frame resizes/reflows scrollers; measuring thumbs per frame forces
    // synchronous layouts (27x per collapse, 45x per split drag, traced).
    // Defer until motion ends.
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
    // A hidden thumb only needs its place once things settle. Measuring it
    // every frame of a pane drag or resize forces a layout per frame.
    if (idleTimer) clearTimeout(idleTimer);
    idleTimer = setTimeout(() => {
      idleTimer = null;
      frame(false);
    }, 120);
  }

  // Only a scroll reveals the thumb (macOS style): entering the box,
  // resizing it or the window, and content changes just re-measure it. A
  // resize re-wraps the text and so moves the offset too, once a frame
  // through a whole sidebar drag; those scrolls measure, they do not reveal.
  let size = "";
  let boxSize = "";
  let resizedAt = -Infinity;
  const onScroll = () => schedule(performance.now() - resizedAt > RESIZE_SCROLL_MS);
  const onMeasure = () => schedule(false);
  const onMutation = () => {
    // Hidden thumbs are invisible and non-interactive; skip DOM-mutation
    // re-measurements during tab switches / streaming until a thumb is visible.
    if (boxZero || !thumbs.some((t) => t.visible)) return;
    schedule(false);
  };
  const onResize = (entries?: ResizeObserverEntry[]) => {
    if (isHiddenBox(el)) {
      hideThumbs();
      return;
    }
    const rect = entries?.[entries.length - 1]?.contentRect;
    if (typeof rect?.width === "number" && typeof rect?.height === "number") {
      if (rect.width <= 0 || rect.height <= 0) {
        boxZero = true;
        hideThumbs();
        return;
      }
      boxZero = false;
      const next = `${Math.round(rect.width)}x${Math.round(rect.height)}`;
      if (boxSize === next) return;
      if (boxSize) resizedAt = performance.now();
      boxSize = next;
    } else if (!layoutMoving()) {
      const next = `${el.clientWidth}x${el.clientHeight}`;
      if (next !== size) {
        size = next;
        resizedAt = performance.now();
      }
    }
    onMeasure();
  };
  el.addEventListener("scroll", onScroll, { passive: true });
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
    if (!(el instanceof HTMLElement) || installed.has(el) || isHiddenBox(el)) return;
    // A canvas ghost is a still copy of a leaving pane, gone in a moment.
    if (el.closest("[data-canvas-ghost]")) return;
    // A box that asks for none gets none: the message rail, whose ticks
    // are its position.
    if (el.dataset.scrollbar === "none") return;
    // The phone app's lists scroll with iOS's own indicator
    // (base/phone-app.css): a page set to its place mid-transition is
    // no scroll to show.
    if (el.closest(".phone-app")) return;
    // A box whose first scroll comes from a rail or split-pane move/drag is no scroll either.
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
  window.addEventListener("resize", () => {
    installed.forEach((_dispose, el) => {
      if (el instanceof HTMLElement && !isHiddenBox(el)) {
        el.dispatchEvent(new Event("overlay-scrollbar:measure"));
      }
    });
  });
}
