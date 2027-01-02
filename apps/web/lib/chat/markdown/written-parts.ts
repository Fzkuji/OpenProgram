/** The parts of a long text that are written: the browser skips the ones off
 *  screen (styles/chat/messages/bubbles.css), so a word at the end costs the
 *  same after a page as after a book. They stay in the document, so find,
 *  selection, copy and screen readers reach all of them. */

import { onViewportMotionChange, viewportMoving } from "../../tabs/canvas/rail-motion.ts";

/** On a part the browser may skip. */
const WRITTEN = "data-written";
/** Batch size when re-observing written parts lazily after a width change. */
const REMEASURE_BATCH = 6;

const pendingParts = new Set<Element>();
const remeasureQueue = new Set<Element>();
let motionSubscribed = false;
let remeasureHandle: number | null = null;
let remeasureViaIdle = false;

function panesMoving(): boolean {
  return viewportMoving();
}

function cancelRemeasure(): void {
  if (remeasureHandle === null) return;
  if (remeasureViaIdle && typeof cancelIdleCallback === "function") {
    cancelIdleCallback(remeasureHandle);
  } else if (typeof cancelAnimationFrame === "function") {
    cancelAnimationFrame(remeasureHandle);
  }
  remeasureHandle = null;
  remeasureViaIdle = false;
}

function drainRemeasureBatch(): void {
  remeasureHandle = null;
  remeasureViaIdle = false;
  if (panesMoving() || !laidOut || remeasureQueue.size === 0) return;
  let processed = 0;
  for (const part of remeasureQueue) {
    remeasureQueue.delete(part);
    if (!part.isConnected || !part.hasAttribute(WRITTEN)) continue;
    // Re-observe without stripping `data-written`: visible parts report their
    // new laid-out height to `laidOut` and update `contain-intrinsic-height`,
    // while off-screen parts stay skipped under `content-visibility: auto`
    // (avoiding a 79ms Layout + 40ms Style settle cliff across off-screen DOM).
    laidOut.unobserve(part);
    laidOut.observe(part);
    processed += 1;
    if (processed >= REMEASURE_BATCH) break;
  }
  if (remeasureQueue.size > 0 && !panesMoving()) {
    scheduleRemeasureDrain();
  }
}

function scheduleRemeasureDrain(): void {
  if (remeasureHandle !== null || remeasureQueue.size === 0 || panesMoving()) return;
  if (typeof requestIdleCallback === "function") {
    remeasureViaIdle = true;
    remeasureHandle = requestIdleCallback(drainRemeasureBatch, { timeout: 250 });
  } else if (typeof requestAnimationFrame === "function") {
    remeasureViaIdle = false;
    remeasureHandle = requestAnimationFrame(drainRemeasureBatch);
  } else {
    drainRemeasureBatch();
  }
}

function flushPendingParts(): void {
  if (panesMoving()) {
    cancelRemeasure();
    return;
  }
  if (pendingParts.size > 0 && laidOut) {
    const due = [...pendingParts];
    pendingParts.clear();
    for (const part of due) {
      if (!part.isConnected) continue;
      laidOut.unobserve(part);
      laidOut.observe(part);
    }
  }
  if (remeasureQueue.size > 0) {
    scheduleRemeasureDrain();
  }
}

function ensureMotionWatch(): void {
  if (motionSubscribed) return;
  motionSubscribed = true;
  onViewportMotionChange(flushPendingParts);
}

// The part takes the height it was last laid out at while it is skipped. The
// browser can remember that itself (`contain-intrinsic-size: auto`), but
// Chromium forgets it when a part is measured again, and the part falls to 0.
const laidOut = typeof ResizeObserver === "undefined" ? null : new ResizeObserver((entries) => {
  if (panesMoving()) {
    ensureMotionWatch();
    for (const { target } of entries) pendingParts.add(target);
    return;
  }
  for (const { target, contentRect } of entries) {
    // Under a hidden pane a part has no height; it keeps the one noted.
    if (!contentRect.height) continue;
    const el = target as HTMLElement;
    const next = `${contentRect.height}px`;
    if (el.style.getPropertyValue("contain-intrinsic-height") !== next) {
      el.style.setProperty("contain-intrinsic-height", next);
    }
    if (!target.hasAttribute(WRITTEN)) target.setAttribute(WRITTEN, "");
  }
});

/** Let the browser skip a part that is finished, once it has been laid out. */
export function partWritten(part: Element): void {
  laidOut?.observe(part);
}

/** The part is written in again. */
export function partOpen(part: Element): void {
  pendingParts.delete(part);
  remeasureQueue.delete(part);
  laidOut?.unobserve(part);
  part.removeAttribute(WRITTEN);
}

/** The width changed: re-observe written parts in small idle batches WITHOUT
 *  stripping `data-written` (`content-visibility: auto`), so off-screen chunks
 *  remain skipped and only visible chunks refresh their intrinsic heights. */
export function measurePartsAgain(root: Element): void {
  if (!laidOut) return;
  ensureMotionWatch();
  for (const part of root.querySelectorAll(`[${WRITTEN}]`)) {
    remeasureQueue.add(part);
  }
  scheduleRemeasureDrain();
}
