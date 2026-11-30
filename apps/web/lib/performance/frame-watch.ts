/**
 * Long animation frames, recorded for the Worker's performance log.
 *
 * A frame over 50 ms (the long-task line) is turned into a small record:
 * its duration, blocking time, the route it was on and its longest scripts
 * (URL, function name, character position, invoker). Records are held in
 * memory and sent together to `POST /api/performance/frames` when the page is idle,
 * at most one batch per {@link FLUSH_DELAY_MS}, at most {@link PER_MINUTE}
 * frames a minute; a hidden page sends what it holds. Nothing is shown:
 * `openprogram performance report` reads the log
 * (docs/reference/design/ui/performance-architecture.html, "Watch").
 *
 * Chromium's `long-animation-frame` entries carry script attribution; where
 * they are missing, `longtask` entries give the duration alone.
 */

export const LONG_FRAME_MS = 50;
export const PER_MINUTE = 30;
export const MAX_BATCH = 20;
export const MAX_SCRIPTS = 3;
export const FLUSH_DELAY_MS = 10_000;
export const ENDPOINT = "/api/performance/frames";

export type FrameScript = {
  url?: string;
  fn?: string;
  pos?: number;
  invoker?: string;
  type?: string;
  ms: number;
};

export type FrameRecord = {
  at: number;
  ms: number;
  blocking?: number;
  render?: number;
  style?: number;
  route: string;
  entry: string;
  scripts?: FrameScript[];
};

/** The parts of a PerformanceScriptTiming this reads. */
type ScriptTiming = {
  duration?: number;
  sourceURL?: string;
  sourceFunctionName?: string;
  sourceCharPosition?: number;
  invoker?: string;
  invokerType?: string;
};

/** The parts of a long-animation-frame (or longtask) entry this reads. */
export type FrameEntry = {
  entryType: string;
  startTime: number;
  duration: number;
  blockingDuration?: number;
  renderStart?: number;
  styleAndLayoutStart?: number;
  scripts?: readonly ScriptTiming[];
};

const ID_SEGMENT = /^(?:\d+|[0-9a-f]{12,}|[0-9a-f-]{20,}|[A-Za-z0-9_-]{24,})$/i;

/** A path with its id-like segments folded, so one page is one route. */
export function routeOf(pathname: string): string {
  return pathname
    .split("/")
    .map((part) => (part && ID_SEGMENT.test(part) ? ":id" : part))
    .join("/") || "/";
}

/** A script URL without its origin or query: the path inside the export. */
function scriptUrl(url: string | undefined): string | undefined {
  if (!url) return undefined;
  try {
    const parsed = new URL(url, "http://local");
    return parsed.origin === "http://local" || parsed.protocol.startsWith("http")
      ? parsed.pathname
      : url.slice(0, 300);
  } catch {
    return url.slice(0, 300);
  }
}

const round = (value: number) => Math.round(value * 10) / 10;

/** The record of one entry, or null when it is not a long frame. */
export function toRecord(entry: FrameEntry, route: string, timeOrigin: number): FrameRecord | null {
  if (!(entry.duration >= LONG_FRAME_MS)) return null;
  const record: FrameRecord = {
    at: Math.round(timeOrigin + entry.startTime),
    ms: round(entry.duration),
    route,
    entry: entry.entryType,
  };
  if (typeof entry.blockingDuration === "number") record.blocking = round(entry.blockingDuration);
  if (entry.renderStart) record.render = round(entry.renderStart - entry.startTime);
  if (entry.styleAndLayoutStart) record.style = round(entry.styleAndLayoutStart - entry.startTime);
  const scripts = [...(entry.scripts ?? [])]
    .sort((a, b) => (b.duration ?? 0) - (a.duration ?? 0))
    .slice(0, MAX_SCRIPTS)
    .map((script): FrameScript => {
      const out: FrameScript = { ms: round(script.duration ?? 0) };
      const url = scriptUrl(script.sourceURL);
      if (url) out.url = url;
      if (script.sourceFunctionName) out.fn = script.sourceFunctionName.slice(0, 200);
      if (typeof script.sourceCharPosition === "number" && script.sourceCharPosition >= 0) {
        out.pos = script.sourceCharPosition;
      }
      if (script.invoker) out.invoker = script.invoker.slice(0, 200);
      if (script.invokerType) out.type = script.invokerType;
      return out;
    });
  if (scripts.length) record.scripts = scripts;
  return record;
}

export type RecorderOptions = {
  send: (records: FrameRecord[]) => void;
  now?: () => number;
  /** Run `callback` when the page is idle (requestIdleCallback in a browser). */
  whenIdle?: (callback: () => void) => void;
  /** Run `callback` after `ms` (setTimeout in a browser). */
  later?: (callback: () => void, ms: number) => void;
  perMinute?: number;
  maxBatch?: number;
  flushDelayMs?: number;
};

/** Holds records, caps them per minute and sends them in idle batches. */
export function createFrameRecorder(options: RecorderOptions) {
  const now = options.now ?? (() => Date.now());
  const whenIdle = options.whenIdle ?? ((callback: () => void) => callback());
  const later = options.later ?? ((callback: () => void, ms: number) => void setTimeout(callback, ms));
  const perMinute = options.perMinute ?? PER_MINUTE;
  const maxBatch = options.maxBatch ?? MAX_BATCH;
  const flushDelayMs = options.flushDelayMs ?? FLUSH_DELAY_MS;
  let held: FrameRecord[] = [];
  let minute = -1;
  let inMinute = 0;
  let scheduled = false;

  function flush() {
    scheduled = false;
    if (!held.length) return;
    const batch = held;
    held = [];
    for (let at = 0; at < batch.length; at += maxBatch) {
      options.send(batch.slice(at, at + maxBatch));
    }
  }

  function schedule() {
    if (scheduled) return;
    scheduled = true;
    later(() => whenIdle(flush), flushDelayMs);
  }

  return {
    /** Hold one record; false when this minute's cap is spent. */
    add(record: FrameRecord): boolean {
      const current = Math.floor(now() / 60_000);
      if (current !== minute) {
        minute = current;
        inMinute = 0;
      }
      if (inMinute >= perMinute) return false;
      inMinute += 1;
      held.push(record);
      schedule();
      return true;
    },
    /** Send whatever is held now (the page is being hidden). */
    flush,
    held: () => held.length,
  };
}

function sendBatch(records: FrameRecord[]) {
  try {
    void fetch(ENDPOINT, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ frames: records }),
      keepalive: true,
      credentials: "same-origin",
    }).catch(() => {});
  } catch {
    // The log loses this batch; the page goes on.
  }
}

/** The entry type this browser can observe, best first; null when neither. */
export function observableType(supported: readonly string[] | undefined): string | null {
  if (!supported) return null;
  if (supported.includes("long-animation-frame")) return "long-animation-frame";
  if (supported.includes("longtask")) return "longtask";
  return null;
}

/** Observe long frames for the life of the page; returns the stop function. */
export function startFrameWatch(): () => void {
  if (typeof window === "undefined" || typeof PerformanceObserver === "undefined") return () => {};
  const type = observableType(PerformanceObserver.supportedEntryTypes);
  if (!type) return () => {};
  const idle = (window as Window & {
    requestIdleCallback?: (callback: () => void, options?: { timeout: number }) => number;
  }).requestIdleCallback;
  const recorder = createFrameRecorder({
    send: sendBatch,
    whenIdle: idle ? (callback) => void idle(callback, { timeout: 5000 }) : undefined,
  });
  const origin = performance.timeOrigin;
  const observer = new PerformanceObserver((list) => {
    const route = routeOf(window.location.pathname);
    for (const entry of list.getEntries()) {
      const record = toRecord(entry as unknown as FrameEntry, route, origin);
      if (record) recorder.add(record);
    }
  });
  try {
    observer.observe({ type, buffered: true });
  } catch {
    return () => {};
  }
  const onHide = () => {
    if (document.visibilityState === "hidden") recorder.flush();
  };
  document.addEventListener("visibilitychange", onHide);
  return () => {
    observer.disconnect();
    document.removeEventListener("visibilitychange", onHide);
    recorder.flush();
  };
}
