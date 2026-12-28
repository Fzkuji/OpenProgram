/**
 * The frame loop every live character shares.
 *
 * The renderer's own loop (open-bot-avatar 0.2.0, dist/dom/clock.js) draws a
 * character under 128 px thirty times a second, but asks for every frame of
 * the display and skips those that come too early. One 16 px character in
 * the composer so kept the whole page making frames, 120 a second on a
 * 120 Hz display, for thirty drawings. Here the loop sleeps on one timer
 * while every character only waits, and asks for one frame when the first
 * is due; there are as many drawings, at the same distance.
 *
 * The package has no way to be given another loop, so the build puts this
 * module where that file is imported (scripts/runtime/bot-frame-clock.cjs).
 * It is that file with the timer added.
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
/** When, on the loop's clock, a character that asked to wait is drawn again. */
const due = new WeakMap<FrameSubscriber, number>();
let frame = 0;
let timer: ReturnType<typeof setTimeout> | null = null;
let pointer: Pointer | null = null;
let listeningVisibility = false;
const startedAt = typeof performance !== "undefined" ? performance.now() : 0;
/** How much earlier than the frame it wants a waiting character is due
 *  (FRAME_SLACK in the package's mount.js), in seconds. */
const SLACK = 0.004;

const seconds = (at: number) => (at - startedAt) / 1000;

function pageHidden(): boolean {
  return typeof document !== "undefined" && document.visibilityState === "hidden";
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
  if (pageHidden()) pauseLoop();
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

function tick(now: number): void {
  frame = 0;
  if (pageHidden()) return;
  const time = seconds(now);
  // A frame asked for on a page at rest may carry the time of the display
  // refresh before the request, before the character is due. What it draws is
  // shown at the refresh after, so it is this character's frame: skipped, the
  // page would make two frames for every drawing.
  const reached = Math.max(time, seconds(performance.now()));
  let busy = false;
  const ready = [...subscribers].filter((subscriber) => {
    const at = due.get(subscriber);
    return at === undefined || at <= reached;
  });
  for (const subscriber of ready) subscriber.measure?.();
  for (const subscriber of ready) {
    // Such a frame counts from the refresh the character was waiting for.
    const at = due.get(subscriber);
    const drawn = at !== undefined && at > time ? at + SLACK : time;
    const next = subscriber.draw(drawn, pointer);
    if (typeof next === "number") {
      due.set(subscriber, drawn + next);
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
  if (pageHidden()) return;
  let first = Infinity;
  for (const subscriber of subscribers) first = Math.min(first, due.get(subscriber) ?? Infinity);
  if (first === Infinity) return;
  // Rounded up: a timer drops the fraction, and would end before the time.
  timer = setTimeout(wake, Math.max(0, Math.ceil((first - seconds(performance.now())) * 1000)));
}

function wake(): void {
  stopTimer();
  if (pageHidden()) return;
  if (!frame && subscribers.size > 0 && typeof requestAnimationFrame !== "undefined") frame = requestAnimationFrame(tick);
}

export function subscribeFrames(subscriber: FrameSubscriber): () => void {
  subscribers.add(subscriber);
  watchVisibility();
  wake();
  return () => {
    subscribers.delete(subscriber);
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
