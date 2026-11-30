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
