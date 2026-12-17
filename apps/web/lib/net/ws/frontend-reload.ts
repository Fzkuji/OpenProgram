// The worker names the Web export it serves on every WebSocket connect and
// whenever an update replaces it (openprogram/interfaces/server/frontend.py).
// This page keeps working on the export it loaded: the worker goes on serving
// the files of earlier versions. So it changes over when nobody is looking, or
// has not touched it for a while, and never while something typed would be
// lost. If a file of its own is gone after all, the page is already broken in
// part, and it changes over at once.

import { JUMP_SHOW_DISTANCE_PX, remainingScroll } from "../../chat/history/chat-scroll.ts";

/** How long the page is left alone before it reloads in plain sight. */
export const CALM_MS = 30_000;
/** The same while an earlier part of a conversation is open: a reload goes back to its latest message. */
export const PLACE_KEPT_MS = 600_000;
const RETRY_MS = 2_000;
const INPUT_EVENTS = ["pointerdown", "pointermove", "keydown", "wheel", "touchstart"] as const;

let loadedBuild: string | undefined;
let waiting = false;
let lastInput = 0;

function holdsUnsavedText(): boolean {
  for (const node of Array.from(document.querySelectorAll("textarea, input, [contenteditable]"))) {
    const element = node as HTMLElement;
    if (element instanceof HTMLTextAreaElement && element.value.trim()) return true;
    if (
      element instanceof HTMLInputElement &&
      element === document.activeElement &&
      !["button", "checkbox", "radio", "range", "submit"].includes(element.type) &&
      element.value.trim()
    ) {
      return true;
    }
    if (element.isContentEditable && element.textContent?.trim()) return true;
  }
  return false;
}

/** Sound or a video that a reload would cut off, also in a hidden page. */
function plays(): boolean {
  return Array.from(document.querySelectorAll("audio, video"))
    .some((node) => !(node as HTMLMediaElement).paused && !(node as HTMLMediaElement).muted);
}

/** Whether a reload now would cost the person in front of this page nothing. */
export function isCalm(now: number): boolean {
  if (holdsUnsavedText() || plays()) return false;
  const alone = now - lastInput;
  const area = document.getElementById("chatArea");
  if (area && remainingScroll(area) > JUMP_SHOW_DISTANCE_PX) return alone >= PLACE_KEPT_MS;
  return document.visibilityState === "hidden" || alone >= CALM_MS;
}

function noteInput(): void {
  lastInput = Date.now();
}

/** A script or stylesheet of this page's own build that cannot be loaded any more. */
function isMissingBuildFile(event: Event): boolean {
  const reason = event instanceof PromiseRejectionEvent ? event.reason : (event as ErrorEvent).error;
  if (reason?.name === "ChunkLoadError") return true;
  const target = event.target;
  const url = target instanceof HTMLScriptElement ? target.src : target instanceof HTMLLinkElement ? target.href : "";
  return url.includes("/_next/static/");
}

export function noteFrontendBuild(id: unknown): void {
  if (typeof id !== "string" || !id) return;
  if (loadedBuild === undefined) {
    loadedBuild = id;
    noteInput();
    for (const name of INPUT_EVENTS) window.addEventListener(name, noteInput, { capture: true, passive: true });
    return;
  }
  if (id !== loadedBuild) reloadWhenCalm();
}

function reloadWhenCalm(): void {
  if (waiting) return;
  waiting = true;
  let broken = false;
  const attempt = () => {
    if (broken ? !holdsUnsavedText() : isCalm(Date.now())) window.location.reload();
  };
  const onFailure = (event: Event) => {
    if (!isMissingBuildFile(event)) return;
    broken = true;
    attempt();
  };
  window.addEventListener("error", onFailure, true);
  window.addEventListener("unhandledrejection", onFailure);
  document.addEventListener("visibilitychange", attempt);
  window.setInterval(attempt, RETRY_MS);
  attempt();
}
