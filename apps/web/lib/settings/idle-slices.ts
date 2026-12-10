/**
 * Work that may wait until the page is drawn: run in the browser's idle
 * time, a few pieces per slice, so none of it lands in the task that draws
 * the page. Settings opening reads every page ahead this way: each read is a
 * `fetch` call, and twenty of them in the opening task held its first paint.
 */

/** Each idle slice stops once less than this is left of it, in ms. */
const SLICE_RESERVE_MS = 2;
/** A busy page still runs it this soon, in ms. */
const IDLE_TIMEOUT_MS = 500;

type IdleDeadline = { timeRemaining(): number; didTimeout?: boolean };
type IdleWindow = {
  requestIdleCallback?: (callback: (deadline: IdleDeadline) => void, options?: { timeout: number }) => number;
  cancelIdleCallback?: (handle: number) => void;
};

/** Run `tasks` in order at idle, as many per slice as the slice has time
 *  for (one at least). A task that throws is logged and the rest go on.
 *  Returns a stop: tasks not yet run are dropped. */
export function runInIdleSlices(tasks: ReadonlyArray<() => void>, scope: IdleWindow = globalThis as IdleWindow): () => void {
  const queue = [...tasks];
  let stopped = false;
  let cancel = () => {};
  const runOne = () => {
    const task = queue.shift()!;
    try { task(); } catch (error) { console.warn("Idle task failed", error); }
  };
  const slice = (deadline: IdleDeadline) => {
    if (stopped) return;
    runOne();
    while (queue.length && deadline.timeRemaining() > SLICE_RESERVE_MS) runOne();
    if (queue.length) schedule();
  };
  const schedule = () => {
    if (typeof scope.requestIdleCallback === "function") {
      const handle = scope.requestIdleCallback(slice, { timeout: IDLE_TIMEOUT_MS });
      cancel = () => scope.cancelIdleCallback?.(handle);
      return;
    }
    // No idle callback (Safari before 18): one task per timer turn, which
    // still leaves the opening task and its paint alone.
    const timer = setTimeout(() => slice({ timeRemaining: () => 0 }), 0);
    cancel = () => clearTimeout(timer);
  };
  if (queue.length) schedule();
  return () => { stopped = true; queue.length = 0; cancel(); };
}

export interface PrefetchQueueOptions {
  /** Maximum number of async prefetch tasks in flight at once (default 2). */
  concurrency?: number;
  /** Delay before starting the queue so the open tab paints and runs first (default 200 ms). */
  initialDelayMs?: number;
  /** Brief pause between launching subsequent tasks so main-thread/worker frames breathe (default 20 ms). */
  gapMs?: number;
  scope?: IdleWindow;
}

/**
 * Run async `tasks` in order with bounded concurrency after an initial idle/delay
 * window, so opening Settings never blasts the Worker or the browser's 6-connection
 * pool with a burst of simultaneous requests. Returns a `stop()` cleanup.
 */
export function runPrefetchQueue(
  tasks: ReadonlyArray<() => Promise<unknown>>,
  options: PrefetchQueueOptions = {},
): () => void {
  if (!tasks.length) return () => {};
  const concurrency = Math.max(1, Math.floor(options.concurrency ?? 2));
  const initialDelayMs = Math.max(0, options.initialDelayMs ?? 200);
  const gapMs = Math.max(0, options.gapMs ?? 20);
  const scope = options.scope ?? (globalThis as IdleWindow);

  let stopped = false;
  let index = 0;
  let inFlight = 0;
  let cancelInitial = () => {};
  const timers = new Set<ReturnType<typeof setTimeout>>();

  const scheduleTimer = (fn: () => void, ms: number) => {
    const timer = setTimeout(() => {
      timers.delete(timer);
      if (!stopped) fn();
    }, ms);
    timers.add(timer);
  };

  const pump = () => {
    while (!stopped && inFlight < concurrency && index < tasks.length) {
      const task = tasks[index++];
      inFlight += 1;
      Promise.resolve()
        .then(() => task())
        .catch((error: unknown) => {
          console.warn("Prefetch task failed", error);
        })
        .finally(() => {
          inFlight -= 1;
          if (stopped || index >= tasks.length) return;
          if (gapMs > 0) {
            scheduleTimer(pump, gapMs);
          } else {
            pump();
          }
        });
    }
  };

  if (initialDelayMs > 0) {
    const timer = setTimeout(() => {
      timers.delete(timer);
      if (!stopped) pump();
    }, initialDelayMs);
    timers.add(timer);
  } else if (typeof scope.requestIdleCallback === "function") {
    const handle = scope.requestIdleCallback(() => {
      if (!stopped) pump();
    }, { timeout: IDLE_TIMEOUT_MS });
    cancelInitial = () => scope.cancelIdleCallback?.(handle);
  } else {
    const timer = setTimeout(() => {
      timers.delete(timer);
      if (!stopped) pump();
    }, 0);
    timers.add(timer);
  }

  return () => {
    stopped = true;
    cancelInitial();
    for (const timer of timers) clearTimeout(timer);
    timers.clear();
  };
}
