/**
 * The frame loop every live character shares.
 *
 * The renderer's own loop (open-bot-avatar 0.2.0, dist/dom/clock.js) plus
 * dist/dom/mount.js caps characters under 128 px to 30 FPS by returning
 * `1 / 30 - 0.004` (~29.3 ms) from `draw()`, even though its animator is fully
 * continuous and delta-time driven. Here we:
 *  - uncap artificial sub-50 ms frame-rate throttles onto native
 *    `requestAnimationFrame` so visible live characters animate smoothly at
 *    any display refresh rate (60 / 120 / 240 / 360 Hz+) with identical speed;
 *  - sleep on a single timer for explicit longer waits (>= 50 ms) and stop
 *    completely (0 rAF, 0 timer) when every character is still / offscreen;
 *  - pause automatically when the page is hidden or when external motion
 *    sources call `setFramesPaused(token, true)` (e.g. rail/canvas transitions).
 *
 * Kept dependency-free so Next/Turbopack alias bundling (`bot-frame-clock.cjs`)
 * and isolated bundle tests work without pulling app modules.
 *
 * MIT License, Copyright (c) 2026 Dominik Scholz. The full text is in
 * node_modules/open-bot-avatar/LICENSE.
 */
interface Pointer {
  x: number;
  y: number;
}

interface FrameSubscriber {
  /** Layout reads, all before the first drawing. */
  measure?: () => void;
  /** Draws; answers whether it needs the next frame, or in how many seconds. */
  draw: (time: number, pointer: Pointer | null) => boolean | number;
}

const subscribers = new Set<FrameSubscriber>();
const pauseTokens = new Set<unknown>();
/** When, on the loop's clock, a character that asked for an explicit longer
 *  wait (>= ARTIFICIAL_CAP_S) is drawn again. */
const due = new WeakMap<FrameSubscriber, number>();
let frame = 0;
let timer: ReturnType<typeof setTimeout> | null = null;
let pointer: Pointer | null = null;
let listeningVisibility = false;
const startedAt = typeof performance !== "undefined" ? performance.now() : 0;
/** How much earlier than the frame it wants a waiting character is due
 *  (FRAME_SLACK in the package's mount.js), in seconds. */
const SLACK = 0.004;
/** Threshold below which a numeric wait represents open-bot-avatar's artificial
 *  30 FPS small-character cap (`1 / 30 - 0.004`) rather than an intentional
 *  longer sleep (e.g. 0.5 s / 1 s). */
const ARTIFICIAL_CAP_S = 0.05;

const seconds = (at: number) => (at - startedAt) / 1000;

function pageHidden(): boolean {
  return typeof document !== "undefined" && document.visibilityState === "hidden";
}

function loopPaused(): boolean {
  return pageHidden() || pauseTokens.size > 0;
}

function stopTimer(): void {
  if (timer !== null) clearTimeout(timer);
  timer = null;
}

function pauseLoop(): void {
  stopTimer();
  if (frame) cancelAnimationFrame(frame);
  frame = 0;
}

function onVisibilityChange(): void {
  if (loopPaused()) pauseLoop();
  else wake();
}

function watchVisibility(): void {
  if (listeningVisibility || typeof document === "undefined" || typeof document.addEventListener !== "function") return;
  listeningVisibility = true;
  document.addEventListener("visibilitychange", onVisibilityChange);
}

function unwatchVisibility(): void {
  if (!listeningVisibility || typeof document === "undefined" || typeof document.removeEventListener !== "function") return;
  listeningVisibility = false;
  document.removeEventListener("visibilitychange", onVisibilityChange);
}

/** Pause or resume the shared avatar frame loop for a scoped caller token
 *  (e.g. while rails or canvas panes are transitioning). */
export function setFramesPaused(token: unknown, active: boolean): void {
  const before = loopPaused();
  if (active) pauseTokens.add(token);
  else pauseTokens.delete(token);
  const after = loopPaused();
  if (after === before) return;
  if (after) pauseLoop();
  else wake();
}

function tick(now: number): void {
  frame = 0;
  if (loopPaused()) return;
  const time = seconds(now);
  const reached = Math.max(time, seconds(performance.now()));
  let busy = false;
  const ready = [...subscribers].filter((subscriber) => {
    const at = due.get(subscriber);
    return at === undefined || at <= reached;
  });
  for (const subscriber of ready) subscriber.measure?.();
  for (const subscriber of ready) {
    const at = due.get(subscriber);
    const drawn = at !== undefined && at > time ? at + SLACK : time;
    const next = subscriber.draw(drawn, pointer);
    if (typeof next === "number" && next >= ARTIFICIAL_CAP_S) {
      due.set(subscriber, drawn + next);
    } else if (typeof next === "number") {
      due.delete(subscriber);
      busy = true;
    } else {
      due.delete(subscriber);
      busy = next || busy;
    }
  }
  if (busy) wake();
  else if (!frame) sleep();
}

/** Until the first waiting character is due; for good when none waits. */
function sleep(): void {
  stopTimer();
  if (loopPaused()) return;
  let first = Infinity;
  for (const subscriber of subscribers) first = Math.min(first, due.get(subscriber) ?? Infinity);
  if (first === Infinity) return;
  timer = setTimeout(wake, Math.max(0, Math.ceil((first - seconds(performance.now())) * 1000)));
}

function wake(): void {
  stopTimer();
  if (loopPaused()) return;
  if (!frame && subscribers.size > 0 && typeof requestAnimationFrame !== "undefined") frame = requestAnimationFrame(tick);
}

export function subscribeFrames(subscriber: FrameSubscriber): () => void {
  subscribers.add(subscriber);
  watchVisibility();
  wake();
  return () => {
    subscribers.delete(subscriber);
    due.delete(subscriber);
    if (subscribers.size > 0) return;
    pauseLoop();
    unwatchVisibility();
  };
}

/** The pointer that characters told to follow it look toward, in viewport
 *  pixels; null when there is none. */
export function setPointer(next: Pointer | null): void {
  pointer = next;
  wake();
}

/** Asks for a frame after a change that is not motion: a colour, a mood. */
export function requestFrame(): void {
  wake();
}
