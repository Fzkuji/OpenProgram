/** What a page reads again when its socket opens.
 *
 *  A page reads over HTTP from its first moment, but hears `changed` frames
 *  only once its socket is open; a change in between reached no one. When
 *  the socket comes back after being down, every topic is read again (frames
 *  of that time are lost and could be anything). The first open is told
 *  exactly: the page asks the Worker what it sent since the page loaded
 *  (`changes_since`, openprogram/host/_platform/changes.py) and reads again
 *  only those topics, so a slow start does not read everything twice. When
 *  the Worker cannot tell, or does not answer, everything is read again. */
import { dispatchMissed, dispatchOpened, dispatchReconnected, type MissedChange } from "@/lib/net/ws/change-bus";

/** Asked a little further back than the page's age: reads start after it,
 *  and the Worker sends a change up to 0.2 s after it happened. The frame
 *  names it, so a Worker that served this page in its first two seconds
 *  still knows that nothing before its start was missed. */
const MARGIN_SECONDS = 2;
const ANSWER_MS = 10_000;

let openedBefore = false;
let waiting: ReturnType<typeof setTimeout> | undefined;

function stopWaiting(): boolean {
  if (waiting === undefined) return false;
  clearTimeout(waiting);
  waiting = undefined;
  return true;
}

/** How long ago a Worker answered with this page. Nothing was read before
 *  that, and a window can wait for a starting Worker long before it. */
function secondsSinceServed(): number {
  if (typeof performance === "undefined") return 0;
  const [page] = performance.getEntriesByType?.("navigation") ?? [];
  const answered = (page as PerformanceNavigationTiming | undefined)?.responseStart ?? 0;
  return Math.max(0, performance.now() - answered) / 1000;
}

/** The socket opened; `send` puts a frame on it. */
export function socketOpened(send: (frame: Record<string, unknown>) => void): void {
  if (openedBefore) {
    stopWaiting();
    dispatchReconnected();
    return;
  }
  openedBefore = true;
  waiting = setTimeout(() => { waiting = undefined; dispatchMissed(null); }, ANSWER_MS);
  const seconds = secondsSinceServed() + MARGIN_SECONDS;
  try {
    send({ action: "changes_since", seconds, margin: MARGIN_SECONDS });
  } catch {
    stopWaiting();
    dispatchMissed(null);
  }
  dispatchOpened();
}

/** The Worker's `changes_since` answer. */
export function missedSinceLoad(data: unknown): void {
  if (!stopWaiting()) return;
  const answer = (data ?? {}) as { complete?: unknown; changes?: unknown };
  if (answer.complete !== true || !Array.isArray(answer.changes)) {
    dispatchMissed(null);
    return;
  }
  const changes: MissedChange[] = [];
  for (const item of answer.changes as unknown[]) {
    const change = item as { topic?: unknown; keys?: unknown };
    if (typeof change?.topic !== "string") continue;
    const keys = Array.isArray(change.keys)
      ? change.keys.filter((key): key is string => typeof key === "string")
      : null;
    changes.push({ topic: change.topic, keys });
  }
  dispatchMissed(changes);
}

/** The socket closed: an unanswered question is covered by the next open,
 *  which reads everything again. */
export function socketClosed(): void {
  stopWaiting();
}
