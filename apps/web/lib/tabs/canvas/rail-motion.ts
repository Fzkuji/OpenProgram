/** Unified viewport motion signal: tracks sidebar/panel rail transitions and
 *  drags (`.rail-shell`, components/layout/use-resizable-rail.ts), canvas pane
 *  drags and transitions (canvas-motion.ts), and browser/Electron window
 *  resizes (passive `window` `"resize"` with settle debounce). Asking costs no
 *  style or layout read.
 *  Unlike canvas-motion.ts this changes nothing about how panes draw
 *  while rails or the window move (native pages keep following); it is for
 *  work that can wait for the move to end, such as an editor measuring its
 *  text, keeping off-screen transcript rows skipped, or deferring tuck-band
 *  and navigation-rail measurements until after paint. */

import { afterNextPaint } from "../../nav/after-paint.ts";
import { canvasPanesMoving, onCanvasMotionChange } from "./canvas-motion.ts";

const RAIL_SHELL = "rail-shell";
/** Idle window after the last `window` `"resize"` event before viewport motion
 *  settles and deferred observers flush post-paint. */
export const WINDOW_RESIZE_SETTLE_MS = 140;
/** Width transitions running, per rail shell. A reversal cancels one and
 *  starts another, so the count, not a flag, says whether one runs. */
const running = new Map<Element, number>();
/** Frame-0 open/close transitions registered synchronously by useResizableRail
 *  before the browser dispatches `transitionrun`. */
const transitioning = new Set<unknown>();
/** Active pointer-drag / glide sizing tokens registered by useResizableRail. */
const sizing = new Set<unknown>();
const listeners = new Set<() => void>();
const sizingListeners = new Set<() => void>();
const viewportListeners = new Set<(moving: boolean) => void>();
const viewportSettleListeners = new Set<() => void>();
let installedDoc: Document | null = null;
let installedWin: EventTarget | null = null;
let resizingWindow = false;
let windowResizeTimer: ReturnType<typeof setTimeout> | null = null;
let lastViewportMoving = canvasPanesMoving();
let cancelViewportSettle: (() => void) | null = null;

function railOf(event: Event): Element | null {
  const target = event.target as Element | null;
  if ((event as TransitionEvent).propertyName !== "width") return null;
  return target?.classList?.contains(RAIL_SHELL) ? target : null;
}

/** A shell taken out of the document gets no end for its transition. */
function prune(): boolean {
  let removed = false;
  for (const shell of running.keys()) {
    if (!shell.isConnected) {
      running.delete(shell);
      removed = true;
    }
  }
  return removed;
}

function computeViewportMoving(): boolean {
  prune();
  return running.size > 0 || sizing.size > 0 || transitioning.size > 0 || canvasPanesMoving() || resizingWindow;
}

function cancelSettle(): void {
  if (cancelViewportSettle) {
    cancelViewportSettle();
    cancelViewportSettle = null;
  }
}

function syncViewportMotion(): void {
  const next = computeViewportMoving();
  if (next === lastViewportMoving) return;
  lastViewportMoving = next;
  if (next) {
    cancelSettle();
    for (const listener of [...viewportListeners]) {
      if (viewportListeners.has(listener)) listener(true);
    }
    return;
  }
  for (const listener of [...viewportListeners]) {
    if (viewportListeners.has(listener)) listener(false);
  }
  if (viewportSettleListeners.size > 0 && !computeViewportMoving()) {
    cancelSettle();
    cancelViewportSettle = afterNextPaint(() => {
      cancelViewportSettle = null;
      if (computeViewportMoving()) return;
      for (const listener of [...viewportSettleListeners]) {
        if (computeViewportMoving()) break;
        if (viewportSettleListeners.has(listener)) listener();
      }
    });
  }
}

onCanvasMotionChange(syncViewportMotion);

const onWindowResize = () => {
  if (windowResizeTimer !== null) clearTimeout(windowResizeTimer);
  resizingWindow = true;
  syncViewportMotion();
  windowResizeTimer = setTimeout(() => {
    windowResizeTimer = null;
    if (!resizingWindow) return;
    resizingWindow = false;
    syncViewportMotion();
  }, WINDOW_RESIZE_SETTLE_MS);
};

/** True while any rail is actively being pointer-dragged or gliding to rest. */
export function railsSizing(): boolean {
  return sizing.size > 0;
}

export function railsMoving(): boolean {
  install();
  if (prune()) syncViewportMotion();
  return running.size > 0 || sizing.size > 0 || transitioning.size > 0;
}

/** True while the browser or desktop window is actively resizing. */
export function windowResizing(): boolean {
  install();
  return resizingWindow;
}

/** True while any rail, canvas pane drag/transition, or window resize is
 *  changing viewport geometry. */
export function viewportMoving(): boolean {
  install();
  if (prune()) syncViewportMotion();
  return running.size > 0 || sizing.size > 0 || transitioning.size > 0 || canvasPanesMoving() || resizingWindow;
}

/** Register or release a Frame-0 rail open/close width transition so
 *  downstream observers (chat viewport settling, scrollbars, tab strip,
 *  composer controls) pause from the click's own frame rather than one frame
 *  late after `transitionrun`. */
export function setRailTransitioning(token: unknown, active: boolean): void {
  const beforeMoving = railsMoving();
  if (active) transitioning.add(token);
  else transitioning.delete(token);
  if (railsMoving() !== beforeMoving) listeners.forEach((listener) => listener());
  syncViewportMotion();
}

/** Register or release an active rail pointer-drag / glide sizing session. */
export function setRailSizing(token: unknown, active: boolean): void {
  const beforeMoving = railsMoving();
  const beforeSizing = sizing.size > 0;
  if (active) sizing.add(token);
  else sizing.delete(token);
  const afterSizing = sizing.size > 0;
  if (afterSizing !== beforeSizing) sizingListeners.forEach((listener) => listener());
  if (railsMoving() !== beforeMoving) listeners.forEach((listener) => listener());
  syncViewportMotion();
}

function update(shell: Element, delta: 1 | -1) {
  const before = railsMoving();
  const next = (running.get(shell) ?? 0) + delta;
  if (next > 0) running.set(shell, next);
  else running.delete(shell);
  if (railsMoving() !== before) listeners.forEach((listener) => listener());
  syncViewportMotion();
}

const onRun = (event: Event) => { const shell = railOf(event); if (shell) update(shell, 1); };
const onStop = (event: Event) => { const shell = railOf(event); if (shell) update(shell, -1); };

function install() {
  if (typeof document !== "undefined" && document !== installedDoc && typeof document.addEventListener === "function") {
    installedDoc = document;
    document.addEventListener("transitionrun", onRun, true);
    document.addEventListener("transitionend", onStop, true);
    document.addEventListener("transitioncancel", onStop, true);
  }
  if (typeof window !== "undefined" && window !== installedWin && typeof window.addEventListener === "function") {
    if (installedWin && typeof installedWin.removeEventListener === "function") {
      installedWin.removeEventListener("resize", onWindowResize);
    }
    if (windowResizeTimer !== null) {
      clearTimeout(windowResizeTimer);
      windowResizeTimer = null;
    }
    const wasResizing = resizingWindow;
    resizingWindow = false;
    installedWin = window;
    window.addEventListener("resize", onWindowResize, { passive: true });
    if (wasResizing) syncViewportMotion();
  }
}

/** Called when a rail starts moving or the last moving one stops. */
export function onRailMotionChange(listener: () => void): () => void {
  install();
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

/** Called when pointer-drag / glide rail sizing starts or the last one stops. */
export function onRailSizingChange(listener: () => void): () => void {
  sizingListeners.add(listener);
  return () => { sizingListeners.delete(listener); };
}

/** Called synchronously when `viewportMoving()` flips between moving and idle.
 *  Use for Frame-0 gating flags and zero-layout-read caches. */
export function onViewportMotionChange(listener: (moving: boolean) => void): () => void {
  install();
  viewportListeners.add(listener);
  return () => { viewportListeners.delete(listener); };
}

/** Called once after the next paint (`afterNextPaint`) when `viewportMoving()`
 *  returns to idle. Cancelled automatically if motion resumes before paint, so
 *  release frames stay free of synchronous forced layouts. */
export function onViewportMotionSettle(listener: () => void): () => void {
  install();
  viewportSettleListeners.add(listener);
  return () => {
    viewportSettleListeners.delete(listener);
    if (viewportSettleListeners.size === 0) cancelSettle();
  };
}

/** Test-only helper to clear any pending window-resize debounce timer between cases. */
export function resetWindowResizeStateForTests(): void {
  if (windowResizeTimer !== null) {
    clearTimeout(windowResizeTimer);
    windowResizeTimer = null;
  }
  if (resizingWindow) {
    resizingWindow = false;
    syncViewportMotion();
  }
}
