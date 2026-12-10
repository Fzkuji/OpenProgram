/**
 * Startup readiness signal for deferring background route/data prefetch until
 * the first live server session list has arrived (or a bounded fallback timer
 * elapses on non-chat routes / offline launches).
 */

let ready = false;
let flushScheduled = false;
const listeners = new Set<() => void>();

function flushListeners(): void {
  flushScheduled = false;
  const pending = [...listeners];
  listeners.clear();
  for (const listener of pending) {
    listener();
  }
}

export function markStartupReady(): void {
  if (ready) return;
  ready = true;
  if (listeners.size === 0 || flushScheduled) return;
  flushScheduled = true;
  if (typeof window !== "undefined" && typeof window.requestAnimationFrame === "function") {
    window.requestAnimationFrame(() => {
      window.requestAnimationFrame(() => {
        setTimeout(flushListeners, 120);
      });
    });
  } else {
    setTimeout(flushListeners, 0);
  }
}

export function onStartupReady(cb: () => void, fallbackMs = 2500): () => void {
  if (ready && !flushScheduled) {
    cb();
    return () => {};
  }
  let done = false;
  let timer: ReturnType<typeof setTimeout> | null = null;
  const fire = () => {
    if (done) return;
    done = true;
    listeners.delete(fire);
    if (timer !== null) {
      clearTimeout(timer);
      timer = null;
    }
    cb();
  };
  listeners.add(fire);
  timer = setTimeout(fire, fallbackMs);
  return () => {
    done = true;
    listeners.delete(fire);
    if (timer !== null) {
      clearTimeout(timer);
      timer = null;
    }
  };
}
