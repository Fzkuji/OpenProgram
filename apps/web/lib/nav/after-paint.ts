/**
 * Feedback first, then the work it stands for.
 *
 * A click that marks what it picked (a tab, a row, a menu item) and also
 * swaps what the page shows would draw both in one frame, so the mark waited
 * for the swap: switching to a long conversation lit its tab only once every
 * row of it had been drawn. The caller marks the pick in the click's own
 * render; the swap runs here, in the task after that frame has been painted.
 */

/** Work still waiting runs after this long even when no frame is painted
 *  (a hidden page draws none). */
export const AFTER_PAINT_FALLBACK_MS = 120;

/** Runs `work` once the next frame has been painted. Returns a cancel. */
export function afterNextPaint(work: () => void): () => void {
  let settled = false;
  let frame = 0;
  let task: ReturnType<typeof setTimeout> | undefined;
  let fallback: ReturnType<typeof setTimeout> | undefined;
  const stop = () => {
    settled = true;
    if (frame && typeof cancelAnimationFrame === "function") cancelAnimationFrame(frame);
    if (task !== undefined) clearTimeout(task);
    if (fallback !== undefined) clearTimeout(fallback);
  };
  const run = () => {
    if (settled) return;
    stop();
    work();
  };
  if (typeof requestAnimationFrame !== "function") {
    task = setTimeout(run, 0);
    return stop;
  }
  // An animation frame callback runs just before the paint; a task queued
  // from it runs after the paint.
  frame = requestAnimationFrame(() => {
    frame = 0;
    task = setTimeout(run, 0);
  });
  fallback = setTimeout(run, AFTER_PAINT_FALLBACK_MS);
  return stop;
}

const waiting = new Map<string, () => void>();

/** As afterNextPaint, for the work of one control: a later call with the
 *  same `key` (the next click on the tab strip) replaces work still
 *  waiting, so only the newest pick is switched to. */
export function afterNextPaintLatest(key: string, work: () => void): void {
  waiting.get(key)?.();
  const cancel = afterNextPaint(() => {
    waiting.delete(key);
    work();
  });
  waiting.set(key, cancel);
}
