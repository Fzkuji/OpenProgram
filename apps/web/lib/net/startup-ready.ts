/**
 * When a start has what the first screen shows: the conversation list and,
 * where one is open, that conversation. What the first screen does not show
 * is read after this (or after a bounded wait on an offline launch): the
 * Worker answers every request with one interpreter, so a read nobody looks
 * at yet delays the ones they are waiting for.
 */

/** Without a Worker nothing arrives; what waited reads anyway after this. */
const FALLBACK_MS = 10_000;

let ready = false;
/** The open conversation the list arrived before, until it arrives too. */
let awaited: string | null = null;
let flushScheduled = false;
const listeners = new Set<() => void>();
/** Conversations that arrived before the list did. */
const arrived = new Set<string>();

function flushListeners(): void {
  flushScheduled = false;
  const pending = [...listeners];
  listeners.clear();
  for (const listener of pending) {
    listener();
  }
}

/** The list arrived. `open` is the conversation on screen, when it is still
 *  being read. */
export function markListArrived(open: string | null): void {
  if (ready) return;
  if (open && !arrived.has(open)) { awaited = open; return; }
  settle();
}

/** A conversation arrived, or cannot be read. */
export function markConversationArrived(id: unknown): void {
  if (ready || typeof id !== "string") return;
  arrived.add(id);
  if (awaited !== null && arrived.has(awaited)) settle();
}

/** Whether the first screen has its content. */
export function startupReady(): boolean {
  return ready && !flushScheduled;
}

function settle(): void {
  if (ready) return;
  ready = true;
  awaited = null;
  arrived.clear();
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

export function onStartupReady(cb: () => void, fallbackMs = FALLBACK_MS): () => void {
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
