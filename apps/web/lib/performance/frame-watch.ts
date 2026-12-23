/**
 * Long animation frames, recorded for the Worker's performance log.
 *
 * A frame over 50 ms (the long-task line) is turned into a small record:
 * its duration and how much of it kept input waiting; the time of its
 * scripts, of style with layout and of painting; the route it was on, the
 * control the person used in it, and its longest scripts (URL, function name,
 * character position, invoker). Every name comes from the code: what cannot be
 * told from text of the person (an element's id, a picture's address, a
 * segment of a path) is folded or left out. Records are held in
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
/** From this one, the parts of a frame are durations; before, `render` and `style` were offsets into it. */
export const FORMAT = 2;
/** Uses of a control remembered until the frame they were in is reported. */
const MAX_USES = 32;

export type FrameScript = {
  url?: string;
  fn?: string;
  pos?: number;
  invoker?: string;
  type?: string;
  ms: number;
};

export type FrameRecord = {
  v: typeof FORMAT;
  at: number;
  ms: number;
  /** How long input would have waited. */
  blocking?: number;
  /** All scripts of the frame; `forced` is the style and layout they asked for themselves. */
  script?: number;
  forced?: number;
  /** Rendering without its scripts: style, layout and what observes them. */
  style?: number;
  paint?: number;
  route: string;
  entry: string;
  control?: string;
  /** The page is a development build, whose times say nothing of the product's. */
  dev?: true;
  scripts?: FrameScript[];
};

/** One use of a control: when, and what the code calls it. */
export type Use = { at: number; control: string };

/** The parts of a PerformanceScriptTiming this reads. */
type ScriptTiming = {
  startTime?: number;
  duration?: number;
  forcedStyleAndLayoutDuration?: number;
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
  paintTime?: number;
  presentationTime?: number | null;
  firstUIEventTimestamp?: number;
  scripts?: readonly ScriptTiming[];
};

const ID_SEGMENT = /^(?:\d+|[0-9a-f]{12,}|[0-9a-f-]{20,}|[a-z0-9-]{24,})$/;
const WORD_SEGMENT = /^[a-z][a-z0-9-]*$/;

/** The pages that have pages below them; below any other comes the name or the id of what it shows. */
const PAGES_WITH_PAGES = new Set(["settings", "menu-overlay"]);

/**
 * A path with every segment folded that is not a word of the code, so one page is one route.
 * The name of a skill or a program can look like such a word, so where one stands is what counts.
 */
export function routeOf(pathname: string): string {
  const parts = pathname.split("/");
  const page = parts[1];
  return parts
    .map((part, at) => {
      if (!part) return part;
      const named = at > 1 && !PAGES_WITH_PAGES.has(page) && (at === 2 || page !== "s");
      return !named && WORD_SEGMENT.test(part) && !ID_SEGMENT.test(part) ? part : ":id";
    })
    .join("/") || "/";
}

const SCRIPT_PATH = /^\/(?:[\w.()~@/[\]-]|%5B|%5D)+\.m?js$/i;

/** A script's path inside the export; of one that is no file of the product, only its scheme. */
function scriptUrl(url: string | undefined): string | undefined {
  if (!url) return undefined;
  try {
    const parsed = new URL(url, "http://local");
    if (!parsed.protocol.startsWith("http")) return parsed.protocol;
    return SCRIPT_PATH.test(parsed.pathname) ? parsed.pathname : "(other)";
  } catch {
    return "(other)";
  }
}

/** A function's name as the engine gives it: an identifier, `get x`, `Object.<anonymous>`. */
const FUNCTION_NAME = /^(?:(?:get|set|async|static|new) )?[\w$.#<>[\]]{1,200}$/;

/** What called a script, without the element's id or address: `IMG[src=…].onload` is `IMG.onload`. */
function invokerName(invoker: string): string | undefined {
  if (/^[a-z][a-z.-]*:\/\//i.test(invoker)) return scriptUrl(invoker);
  const name = invoker.replace(/[#[][^]*?(?=\.on[a-z]+$|$)/, "");
  return /^[\w.:-]{1,100}$/.test(name) ? name : undefined;
}

const CONTROL_NAME = /^[a-z]+(?:-[a-z]+)*$/;

/** The control an element belongs to: its `data-control`, or else the component that drew it. */
export function controlOf(target: EventTarget | null): string | undefined {
  const element = target as Partial<Element> | null;
  if (typeof element?.closest !== "function") return undefined;
  for (const name of ["data-control", "data-slot"]) {
    const value = element.closest(`[${name}]`)?.getAttribute(name);
    if (value && value.length <= 48 && CONTROL_NAME.test(value)) return value;
  }
  return undefined;
}

const round = (value: number) => Math.round(value * 10) / 10;
const sum = (values: readonly (number | undefined)[]) => values.reduce<number>((all, value) => all + (value ?? 0), 0);

/** The record of one entry, or null when it is not a long frame. */
export function toRecord(
  entry: FrameEntry,
  route: string,
  timeOrigin: number,
  about: { uses?: readonly Use[]; dev?: boolean } = {},
): FrameRecord | null {
  if (!(entry.duration >= LONG_FRAME_MS)) return null;
  const end = entry.startTime + entry.duration;
  const record: FrameRecord = {
    v: FORMAT,
    at: Math.round(timeOrigin + entry.startTime),
    ms: round(entry.duration),
    // A long task is one block; its first 50 ms are not counted, as in a frame's own number.
    blocking: round(entry.blockingDuration ?? entry.duration - LONG_FRAME_MS),
    route,
    entry: entry.entryType,
  };
  if (entry.scripts) {
    record.script = round(sum(entry.scripts.map((script) => script.duration)));
    record.forced = round(sum(entry.scripts.map((script) => script.forcedStyleAndLayoutDuration)));
  }
  // What is left of the rendering without the scripts it ran. `styleAndLayoutStart` does not tell it:
  // Chromium has done the frame's first style and layout by then.
  const from = entry.renderStart;
  if (from) {
    const within = (entry.scripts ?? []).filter((script) => (script.startTime ?? 0) >= from);
    record.style = round(Math.max(0, (entry.paintTime || end) - from - sum(within.map((script) => script.duration))));
  }
  if (entry.paintTime && entry.presentationTime) record.paint = round(entry.presentationTime - entry.paintTime);
  const first = entry.firstUIEventTimestamp;
  const control = first ? about.uses?.find((use) => use.at >= first - 1 && use.at <= end)?.control : undefined;
  if (control) record.control = control;
  if (about.dev) record.dev = true;
  const scripts = [...(entry.scripts ?? [])]
    .sort((a, b) => (b.duration ?? 0) - (a.duration ?? 0))
    .slice(0, MAX_SCRIPTS)
    .map((script): FrameScript => {
      const out: FrameScript = { ms: round(script.duration ?? 0) };
      const url = scriptUrl(script.sourceURL);
      if (url) out.url = url;
      if (script.sourceFunctionName && FUNCTION_NAME.test(script.sourceFunctionName)) out.fn = script.sourceFunctionName;
      if (typeof script.sourceCharPosition === "number" && script.sourceCharPosition >= 0) {
        out.pos = script.sourceCharPosition;
      }
      const invoker = script.invoker && invokerName(script.invoker);
      if (invoker) out.invoker = invoker;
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

const USES = ["pointerdown", "click", "keydown"] as const;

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
  const dev = process.env.NODE_ENV !== "production";
  const uses: Use[] = [];
  const onUse = (event: Event) => {
    const control = controlOf(event.target);
    if (!control) return;
    uses.push({ at: event.timeStamp, control });
    if (uses.length > MAX_USES) uses.shift();
  };
  // Only a frame's own entry says whether it was long, so what was used is noted before.
  const listening = { capture: true, passive: true };
  const observer = new PerformanceObserver((list) => {
    const route = routeOf(window.location.pathname);
    for (const entry of list.getEntries()) {
      const record = toRecord(entry as unknown as FrameEntry, route, origin, { uses, dev });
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
  for (const type of USES) document.addEventListener(type, onUse, listening);
  return () => {
    observer.disconnect();
    document.removeEventListener("visibilitychange", onHide);
    for (const type of USES) document.removeEventListener(type, onUse, listening);
    recorder.flush();
  };
}
