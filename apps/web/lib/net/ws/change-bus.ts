/** The window's side of the Worker's change notices, without React: who
 *  listens to which topic, and the socket coming back. `changes.ts` adds the
 *  hook that reads again when told. */
export type Handler = (keys: readonly string[] | null) => void;

const handlers = new Map<string, Set<Handler>>();

/** Call `handler` whenever `topic` changes. Returns the unsubscribe. */
export function onChanged(topic: string, handler: Handler): () => void {
  let set = handlers.get(topic);
  if (!set) handlers.set(topic, (set = new Set()));
  set.add(handler);
  return () => {
    set.delete(handler);
    if (set.size === 0) handlers.delete(topic);
  };
}

/** A `changed` frame from the Worker. */
export function dispatchChanged(topic: string, keys: readonly string[] | null): void {
  for (const handler of [...(handlers.get(topic) ?? [])]) {
    try {
      handler(keys);
    } catch (error) {
      console.error("[changes] handler failed", topic, error);
    }
  }
}

const reconnectHandlers = new Set<() => void>();
const missedAllHandlers = new Set<() => void>();

/** Call `handler` each time the socket opens, the first time included: a
 *  request that went unanswered while it was down is asked again. Returns
 *  the unsubscribe. */
export function onReconnected(handler: () => void): () => void {
  reconnectHandlers.add(handler);
  return () => { reconnectHandlers.delete(handler); };
}

/** Call `handler` when the window may have missed changes of every topic,
 *  for a cache that holds answers no topic names. Returns the unsubscribe. */
export function onMissedEverything(handler: () => void): () => void {
  missedAllHandlers.add(handler);
  return () => { missedAllHandlers.delete(handler); };
}

function runAll(set: Set<() => void>, what: string): void {
  for (const handler of [...set]) {
    try {
      handler();
    } catch (error) {
      console.error(`[changes] ${what} handler failed`, error);
    }
  }
}

export type MissedChange = { topic: string; keys: readonly string[] | null };

/** Changes the window was not told: the named ones, or (`null`) possibly
 *  every topic. */
export function dispatchMissed(missed: readonly MissedChange[] | null): void {
  if (missed === null) {
    for (const topic of [...handlers.keys()]) dispatchChanged(topic, null);
    runAll(missedAllHandlers, "missed-everything");
    return;
  }
  for (const change of missed) dispatchChanged(change.topic, change.keys);
}

/** The socket opened. */
export function dispatchOpened(): void {
  runAll(reconnectHandlers, "reconnect");
}

/** The socket came back: whatever changed meanwhile was not told. */
export function dispatchReconnected(): void {
  dispatchMissed(null);
  dispatchOpened();
}
