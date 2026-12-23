/**
 * Get each character's shape ready before it is drawn.
 *
 * The renderer prepares a shape the first time it draws it: it infers the
 * shape's volume from its outline, 25 to 90 ms a shape, and keeps the
 * result for the page's life. A menu that shows seventeen Agents for the
 * first time asked for all of that in one frame, over half a second with
 * the page frozen. Here the shapes are prepared one per task instead, with
 * frame-budget yielding between tasks, and only those somebody is about to
 * see: the shapes of characters on the page, then, in genuine idle time, those
 * a control will show once it is opened (warmShapes, called as the user goes
 * for it). One shape cannot be split, and is longer than any idle period, so
 * preparing the whole catalogue at every page load dropped frames for shapes
 * most pages never draw. Hidden documents and busy streaming frames are
 * skipped. Until its shape is ready a character shows as its flat glyph (./glyph.ts)
 * in its colours, the same size and place.
 */
import type { BotRuntime } from "./runtime";

interface IdleDeadlineLike {
  didTimeout?: boolean;
  timeRemaining?: () => number;
}
type IdleRequest = (run: (deadline?: IdleDeadlineLike) => void, options?: { timeout: number }) => number;
type IdleCancel = (handle: number) => void;

const MIN_IDLE_BUDGET_MS = 12;
const MIN_TASK_YIELD_MS = 16;
const MAX_TASK_YIELD_MS = 48;

const ready = new Set<string>();
const listeners = new Set<() => void>();
/** Shapes waiting, the wanted ones first. */
let queue: string[] = [];
/** Shapes a character on the page is waiting for. */
const wanted = new Set<string>();
let scheduledKind: "task" | "idle" | null = null;
let scheduledHandle: ReturnType<typeof setTimeout> | number | null = null;
let visibilityWatching = false;
let lastPrepareMs = 0;
let runtime: BotRuntime | null = null;

export function shapeReady(shape: string): boolean {
  return ready.has(shape);
}

export function watchShapes(listener: () => void): () => void {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

function documentHidden(): boolean {
  return typeof document !== "undefined" && document.visibilityState === "hidden";
}

function stopVisibilityWatch(): void {
  if (!visibilityWatching || typeof document === "undefined") return;
  visibilityWatching = false;
  document.removeEventListener?.("visibilitychange", onVisibilityChange);
}

function onVisibilityChange(): void {
  if (documentHidden()) return;
  stopVisibilityWatch();
  schedule();
}

function watchVisibility(): void {
  if (visibilityWatching || typeof document === "undefined" || typeof document.addEventListener !== "function") {
    return;
  }
  visibilityWatching = true;
  document.addEventListener("visibilitychange", onVisibilityChange);
}

function cancelScheduled(): void {
  if (scheduledKind === null) return;
  const kind = scheduledKind;
  const handle = scheduledHandle;
  scheduledKind = null;
  scheduledHandle = null;
  if (handle === null) return;
  if (kind === "task") {
    clearTimeout(handle as ReturnType<typeof setTimeout>);
  } else {
    const cancel = (globalThis as { cancelIdleCallback?: IdleCancel }).cancelIdleCallback;
    if (typeof cancel === "function") cancel(handle as number);
  }
}

function prepareOne(): void {
  const shape = queue.shift();
  if (!shape || !runtime) return;
  wanted.delete(shape);
  if (!ready.has(shape)) {
    const started = typeof performance !== "undefined" ? performance.now() : 0;
    try {
      runtime.prepare(shape);
    } catch {
      // A shape that cannot be prepared is drawn by the renderer's own
      // fallback; waiting on it would leave the glyph up for good.
    }
    if (started > 0 && typeof performance !== "undefined") {
      lastPrepareMs = Math.max(0, performance.now() - started);
    }
    ready.add(shape);
    if (listeners.size > 0) {
      for (const listener of [...listeners]) listener();
    }
  }
  schedule();
}

function runTask(): void {
  scheduledKind = null;
  scheduledHandle = null;
  if (documentHidden()) {
    watchVisibility();
    return;
  }
  prepareOne();
}

function runIdle(deadline?: IdleDeadlineLike): void {
  scheduledKind = null;
  scheduledHandle = null;
  if (documentHidden()) {
    watchVisibility();
    return;
  }
  // When running under a real browser requestIdleCallback, yield back if this
  // frame does not have enough genuine idle budget left (unless a character on
  // screen jumped to the front via wantShape meanwhile).
  if (
    deadline
    && !wanted.has(queue[0])
    && typeof deadline.timeRemaining === "function"
    && deadline.timeRemaining() < MIN_IDLE_BUDGET_MS
  ) {
    schedule();
    return;
  }
  prepareOne();
}

/** One shape per task: a wanted one after yielding a paint frame; the rest in
 *  genuine browser idle time (no forced timeout during active streaming). */
function schedule(): void {
  if (scheduledKind === "idle" && queue.length > 0 && wanted.has(queue[0])) {
    cancelScheduled();
  }
  if (scheduledKind !== null || !queue.length || !runtime) return;
  if (documentHidden()) {
    watchVisibility();
    return;
  }
  const idle = (globalThis as { requestIdleCallback?: IdleRequest }).requestIdleCallback;
  if (wanted.has(queue[0]) || !idle) {
    scheduledKind = "task";
    const yieldMs = lastPrepareMs > 0
      ? Math.min(MAX_TASK_YIELD_MS, Math.max(MIN_TASK_YIELD_MS, Math.ceil(lastPrepareMs)))
      : MIN_TASK_YIELD_MS;
    scheduledHandle = setTimeout(runTask, yieldMs);
  } else {
    scheduledKind = "idle";
    scheduledHandle = idle(runIdle);
  }
}

/** Ask for `shape` before the shapes merely waiting. */
export function wantShape(shape: string): void {
  if (ready.has(shape)) return;
  wanted.add(shape);
  queue = [...queue.filter((queued) => wanted.has(queued) && queued !== shape), shape,
    ...queue.filter((queued) => !wanted.has(queued))];
  schedule();
}

/** Prepare `shapes` in idle time, after those a character waits for: for a
 *  control that will show them, when the pointer or the focus reaches it. */
export function warmShapes(shapes: readonly string[]): void {
  queue = [...queue, ...new Set(shapes.filter((shape) => !ready.has(shape) && !queue.includes(shape)))];
  schedule();
}

/** Start preparing once the renderer is in. */
export function startWarming(next: BotRuntime): void {
  if (runtime) return;
  runtime = next;
  schedule();
}

/** Test seam: forget what was prepared. */
export function resetWarming(): void {
  cancelScheduled();
  stopVisibilityWatch();
  ready.clear();
  queue = [];
  wanted.clear();
  lastPrepareMs = 0;
  runtime = null;
}
