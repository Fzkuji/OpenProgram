// one language in this file: its errors are read by an agent
// Video recording of one pane of this window, asked for by an Agent.
//
// The worker sends `record_panes`, `record_start` and `record_stop` over the
// App socket (the `webtab.command` control plane). This page captures its own
// frame as a media stream, crops the stream to the pane's element, encodes
// H.264 MP4 and hands the chunks to the main process, which writes the file.
// Nothing here is reachable by a person: there is no menu, button or shortcut.
// The only thing a person sees is an outline around the pane being recorded.

import type { CenterTab } from "@/lib/tabs/store/types";
import type { DesktopBridge } from "../bridge/bridge-api";

export type PaneRow = { id: string; kind: string; title: string; width: number; height: number };

export type RecordCommand = {
  op?: string;
  req_id?: string;
  session_id?: string;
  pane?: string;
  path?: string;
  max_duration?: number;
  discard?: boolean;
  reason?: string;
};

export type RecordReply = {
  ok: boolean;
  error?: string;
  reason_code?: string;
  panes?: PaneRow[];
  recording?: Record<string, string | number | boolean>;
};

type Pane = PaneRow & { element: HTMLElement | null; sessionId?: string };

type Finished = {
  sessionId: string;
  pane: string;
  path: string;
  bytes: number;
  seconds: number;
  width: number;
  height: number;
  fps: number;
  ended: string;
};

type Active = {
  id: string;
  sessionId: string;
  pane: string;
  width: number;
  height: number;
  fps: number;
  /** Ends the recording once; later calls return the same result. */
  end(reason: string, discard?: boolean): Promise<Finished | null>;
};

const MIME = "video/mp4;codecs=avc1";
const FRAME_RATE = 60;
const BITS_PER_SECOND = 8_000_000;
/** How long a window that does not show the conversation waits before it
 *  answers, so the window that does show it answers first. */
const FALLBACK_REPLY_MS = 400;

let active: Active | null = null;
/** A recording that ended by itself, kept until its conversation collects it. */
let finished: Finished | null = null;

const KIND_NAMES: Record<string, string> = {
  session: "conversation", file: "file", web: "web", ntp: "new tab", builtin: "page", application: "application", window: "app window",
};

const PANE_SELECTOR =
  "[data-center-tab-id], [data-file-pane-id], #sidebar, .right-sidebar, .right-sidebar .right-view[data-view], [data-secondary-rail], [class*='secondary-rail_rail']";

function isElementVisible(element: HTMLElement): boolean {
  if (element.offsetWidth < 16 || element.offsetHeight < 16) return false;
  if (typeof window !== "undefined" && typeof window.getComputedStyle === "function" && typeof Element !== "undefined" && element instanceof Element) {
    const style = window.getComputedStyle(element);
    if (style.display === "none" || style.visibility === "hidden" || Number(style.opacity || "1") === 0) return false;
  }
  return true;
}

const SIDEBAR_TITLES: Record<string, string> = {
  files: "Files",
  running: "Activity",
  resources: "Resources",
  detail: "Detail",
  context: "Context",
};

/** The panes on screen now: center tabs, canvas panes, sidebars, right-sidebar panels, and secondary rails. */
export function visiblePanes(tabs: readonly CenterTab[], root: ParentNode = document): Pane[] {
  const panes: Pane[] = [];
  const seen = new Set<string>();
  let railCount = 0;
  for (const element of root.querySelectorAll<HTMLElement>(PANE_SELECTOR)) {
    if (!isElementVisible(element)) continue;
    const tabId = element.dataset?.centerTabId || element.dataset?.filePaneId || "";
    if (tabId) {
      if (seen.has(tabId)) continue;
      const tab = tabs.find(candidate => candidate.id === tabId);
      if (!tab) continue;
      seen.add(tabId);
      panes.push({
        id: tabId,
        kind: KIND_NAMES[tab.kind] ?? tab.kind,
        title: tab.title || tab.navigationRoute || "",
        width: element.offsetWidth,
        height: element.offsetHeight,
        element,
        sessionId: tab.kind === "session" ? tab.sessionId : undefined,
      });
      continue;
    }
    if (element.id === "sidebar") {
      if (seen.has("sidebar-left")) continue;
      seen.add("sidebar-left");
      panes.push({
        id: "sidebar-left",
        kind: "sidebar",
        title: element.getAttribute?.("aria-label") || "Sidebar",
        width: element.offsetWidth,
        height: element.offsetHeight,
        element,
      });
      continue;
    }
    if (element.classList?.contains?.("right-sidebar")) {
      if (seen.has("sidebar-right")) continue;
      seen.add("sidebar-right");
      panes.push({
        id: "sidebar-right",
        kind: "sidebar",
        title: element.getAttribute?.("aria-label") || "Right sidebar",
        width: element.offsetWidth,
        height: element.offsetHeight,
        element,
      });
      continue;
    }
    if (element.classList?.contains?.("right-view") && element.dataset?.view) {
      const view = element.dataset.view;
      const id = `sidebar-right:${view}`;
      if (seen.has(id)) continue;
      seen.add(id);
      panes.push({
        id,
        kind: "panel",
        title: SIDEBAR_TITLES[view] ?? view,
        width: element.offsetWidth,
        height: element.offsetHeight,
        element,
      });
      continue;
    }
    const isSecondaryRail =
      element.dataset?.secondaryRail !== undefined
      || (typeof element.className === "string" && element.className.includes("secondary-rail_rail"));
    if (isSecondaryRail) {
      railCount += 1;
      const id = railCount === 1 ? "secondary-rail" : `secondary-rail:${railCount}`;
      if (seen.has(id)) continue;
      seen.add(id);
      panes.push({
        id,
        kind: "sidebar",
        title: element.getAttribute?.("aria-label") || "Secondary rail",
        width: element.offsetWidth,
        height: element.offsetHeight,
        element,
      });
    }
  }
  return panes;
}

const rows = (panes: readonly Pane[]): PaneRow[] =>
  panes.map(({ id, kind, title, width, height }) => ({ id, kind, title, width, height }));

/** The pane a call names, or why it cannot be recorded. */
export function choosePane(
  name: string | undefined,
  sessionId: string | undefined,
  panes: readonly Pane[],
  windowSize: { width: number; height: number },
): { pane: Pane } | { error: string; reason_code: string } {
  if (name === "window") {
    return { pane: { id: "window", kind: "window", title: "", ...windowSize, element: null } };
  }
  if (name === "conversation") {
    const own = panes.find(pane => pane.kind === "conversation" && !!sessionId && pane.sessionId === sessionId);
    return own ? { pane: own } : {
      reason_code: "conversation_not_shown",
      error: "this conversation's pane is not on screen in a window; panes lists what can be recorded",
    };
  }
  const pane = name ? panes.find(candidate => candidate.id === name) : undefined;
  if (!pane) {
    return {
      reason_code: "unknown_pane",
      error: name ? `no pane ${JSON.stringify(name)} is on screen` : "pane is required: \"conversation\", \"window\", or an id from panes",
    };
  }
  return { pane };
}

const even = (value: number) => Math.max(2, Math.round(value / 2) * 2);
const hex = () => Array.from(crypto.getRandomValues(new Uint8Array(8)), byte => byte.toString(16).padStart(2, "0")).join("");
const sleep = (ms: number) => new Promise<void>(resolve => window.setTimeout(resolve, ms));

/** Call `moved` whenever the element may have moved or changed size: it
 *  or an ancestor resized or had its style or class changed, the window
 *  resized or scrolled, and on each frame while a transition or animation
 *  around it runs. Returns the stop. */
export function followElement(element: HTMLElement, moved: () => void): () => void {
  const chain: HTMLElement[] = [];
  for (let node: HTMLElement | null = element; node; node = node.parentElement) chain.push(node);
  const resize = new ResizeObserver(() => moved());
  const restyle = new MutationObserver(() => moved());
  for (const node of chain) {
    resize.observe(node);
    restyle.observe(node, { attributes: true, attributeFilter: ["style", "class"] });
  }
  let running = 0;
  let frame = 0;
  const step = () => {
    moved();
    frame = running > 0 ? window.requestAnimationFrame(step) : 0;
  };
  const around = (event: Event) => event.target instanceof Node && event.target.contains(element);
  const start = (event: Event) => {
    if (!around(event)) return;
    running += 1;
    if (!frame) frame = window.requestAnimationFrame(step);
  };
  const stop = (event: Event) => {
    if (!around(event)) return;
    running = Math.max(0, running - 1);
    moved();
  };
  const starts = ["transitionrun", "animationstart"];
  const stops = ["transitionend", "transitioncancel", "animationend", "animationcancel"];
  for (const type of starts) document.addEventListener(type, start, true);
  for (const type of stops) document.addEventListener(type, stop, true);
  window.addEventListener("resize", moved);
  document.addEventListener("scroll", moved, true);
  return () => {
    resize.disconnect();
    restyle.disconnect();
    if (frame) window.cancelAnimationFrame(frame);
    for (const type of starts) document.removeEventListener(type, start, true);
    for (const type of stops) document.removeEventListener(type, stop, true);
    window.removeEventListener("resize", moved);
    document.removeEventListener("scroll", moved, true);
  };
}

/** Call `closed` once when the element leaves the page or is hidden (no
 *  width): told by the page's tree and the element's size. Returns the stop. */
export function watchClosed(element: HTMLElement, closed: () => void): () => void {
  let done = false;
  const close = () => {
    if (done) return;
    done = true;
    stop();
    closed();
  };
  // The size comes with the observation; the tree check needs no layout.
  const resize = new ResizeObserver(entries => {
    if (!element.isConnected || entries.some(entry => entry.contentRect.width === 0)) close();
  });
  resize.observe(element);
  const tree = new MutationObserver(() => { if (!element.isConnected) close(); });
  tree.observe(document.body, { childList: true, subtree: true });
  const stop = () => { resize.disconnect(); tree.disconnect(); };
  return () => { done = true; stop(); };
}

/** An accent line just outside the pane, so it is never in the picture. */
function outline(element: HTMLElement): () => void {
  const ring = document.createElement("div");
  ring.setAttribute("data-pane-recording-outline", "");
  ring.setAttribute("aria-hidden", "true");
  Object.assign(ring.style, {
    position: "fixed", pointerEvents: "none", zIndex: "2147483000", boxSizing: "border-box",
    border: "2px solid var(--theme-accent)", borderRadius: "8px",
  });
  const place = () => {
    const rect = element.getBoundingClientRect();
    Object.assign(ring.style, {
      left: `${rect.left - 2}px`, top: `${rect.top - 2}px`,
      width: `${rect.width + 4}px`, height: `${rect.height + 4}px`,
    });
  };
  place();
  document.body.appendChild(ring);
  const stop = followElement(element, place);
  return () => { stop(); ring.remove(); };
}

class WebTabUnavailableError extends Error {
  reason_code = "web_tab_unavailable";
  constructor(message: string) { super(message); }
}

async function begin(
  bridge: DesktopBridge,
  pane: Pane,
  sessionId: string,
  filePath: string,
  maxSeconds: number,
): Promise<Active> {
  const api = bridge.paneRecording!;
  const scale = window.devicePixelRatio || 1;
  const width = even(pane.width * scale);
  const height = even(pane.height * scale);
  const isWebTab = pane.kind === "web";
  if (!(await api.arm(isWebTab ? pane.id : undefined))) {
    if (isWebTab) {
      throw new WebTabUnavailableError("web tab frame is not available to record; ensure the tab is open and loaded, then try again");
    }
    throw new Error("the App refused to capture this window");
  }
  // The stream scales what it captures to these sizes, so they are the pane's own pixels.
  const stream = await navigator.mediaDevices.getDisplayMedia({
    video: { frameRate: FRAME_RATE, width: { ideal: width }, height: { ideal: height } },
    audio: false,
  });
  const id = hex();
  let removeOutline = () => {};
  let opened = false;
  try {
    const track = stream.getVideoTracks()[0] as MediaStreamTrack & { cropTo?(target: unknown): Promise<void> };
    if (isWebTab) {
      // The stream is already the site's own main frame; only show the outline around its tab container.
      if (pane.element) removeOutline = outline(pane.element);
    } else if (pane.element) {
      const cropTarget = (window as unknown as { CropTarget?: { fromElement(element: Element): Promise<unknown> } }).CropTarget;
      if (!cropTarget || !track.cropTo) throw new Error("this App build cannot crop a capture to a pane");
      await track.cropTo(await cropTarget.fromElement(pane.element));
      // Frames from before the crop are still in flight; let them pass.
      await sleep(250);
      removeOutline = outline(pane.element);
    }
    if (!(await api.open(id, filePath))) throw new Error(`cannot write ${filePath}`);
    opened = true;
    const recorder = new MediaRecorder(stream, { mimeType: MIME, videoBitsPerSecond: BITS_PER_SECOND });
    let writes: Promise<unknown> = Promise.resolve();
    let failed = false;
    recorder.ondataavailable = (event) => {
      if (!event.data.size) return;
      writes = writes.then(async () => {
        if (!(await api.write(id, await event.data.arrayBuffer()))) failed = true;
      }).catch(() => { failed = true; });
    };
    const stopped = new Promise<void>(resolve => { recorder.onstop = () => resolve(); });
    recorder.start(1000);
    const startedAt = performance.now();

    let ending: Promise<Finished | null> | null = null;
    const end = (reason: string, discard = false) => {
      ending ??= (async () => {
        window.clearTimeout(limit);
        stopWatching();
        const seconds = Math.round((performance.now() - startedAt) / 10) / 100;
        if (recorder.state !== "inactive") recorder.stop();
        await stopped;
        await writes;
        stream.getTracks().forEach(item => item.stop());
        removeOutline();
        const file = await api.close(id, discard || failed);
        if (active?.id === id) active = null;
        if (discard || failed || !file?.path) return null;
        return { sessionId, pane: pane.id, path: file.path, bytes: file.bytes, seconds, width, height, fps: FRAME_RATE, ended: reason };
      })();
      return ending;
    };
    // A recording nobody stops ends itself, and waits to be collected.
    const keep = (reason: string) => { void end(reason).then(result => { if (result) finished = result; }); };
    const limit = window.setTimeout(() => keep("limit"), maxSeconds * 1000);
    const stopWatching = pane.element ? watchClosed(pane.element, () => keep("pane closed")) : () => {};
    track.addEventListener("ended", () => keep("capture ended"));
    return { id, sessionId, pane: pane.id, width, height, fps: FRAME_RATE, end };
  } catch (error) {
    stream.getTracks().forEach(item => item.stop());
    removeOutline();
    if (opened) await api.close(id, true).catch(() => null);
    throw error;
  }
}

const recordingFields = (result: Finished) => ({
  pane: result.pane, path: result.path, bytes: result.bytes, seconds: result.seconds,
  width: result.width, height: result.height, fps: result.fps, ended: result.ended,
});

/** Answer one recording command, or stay silent when another window should. */
export function handleRecordCommand(
  bridge: DesktopBridge,
  command: RecordCommand,
  tabs: readonly CenterTab[],
  reply: (result: RecordReply) => void,
): void {
  const sessionId = command.session_id || "";
  const showsConversation = !!sessionId && tabs.some(tab => tab.kind === "session" && tab.sessionId === sessionId);
  const holds = (active?.sessionId === sessionId || finished?.sessionId === sessionId) && !!sessionId;
  // The window that shows the conversation (or holds its recording) answers at once;
  // the main window answers for a conversation no window shows.
  const delay = showsConversation || holds ? 0 : bridge.windowId === "main" ? FALLBACK_REPLY_MS : -1;
  if (delay < 0) return;
  const run = () => {
    void answer(bridge, command, tabs, sessionId).then(reply, (error: unknown) => reply({
      ok: false,
      reason_code: error instanceof WebTabUnavailableError ? error.reason_code : "recording_failed",
      error: error instanceof Error ? error.message : String(error),
    }));
  };
  if (delay) window.setTimeout(run, delay); else run();
}

async function answer(
  bridge: DesktopBridge,
  command: RecordCommand,
  tabs: readonly CenterTab[],
  sessionId: string,
): Promise<RecordReply> {
  const panes = visiblePanes(tabs);
  if (command.op === "record_panes") return { ok: true, panes: rows(panes) };

  if (command.op === "record_stop") {
    const reason = typeof command.reason === "string" && command.reason.trim()
      ? command.reason.trim().slice(0, 64)
      : "stopped";
    if (active && active.sessionId === sessionId) {
      const result = await active.end(reason, command.discard === true);
      if (command.discard === true) return { ok: true, recording: { discarded: true } };
      if (!result) return { ok: false, reason_code: "recording_failed", error: "the recording could not be written" };
      return { ok: true, recording: recordingFields(result) };
    }
    if (finished && finished.sessionId === sessionId) {
      const result = finished;
      finished = null;
      return { ok: true, recording: recordingFields(result) };
    }
    return { ok: false, reason_code: "not_recording", error: "Nothing is being recorded; call start_video_recording first." };
  }

  if (!bridge.paneRecording || typeof MediaRecorder === "undefined" || !MediaRecorder.isTypeSupported(MIME)) {
    return { ok: false, reason_code: "recording_unavailable", error: "this App build cannot record video; update the desktop App" };
  }
  if (active) {
    return {
      ok: false, reason_code: "already_recording",
      error: active.sessionId === sessionId
        ? `Already recording ${active.pane}; call stop_video_recording first.`
        : "Another conversation is recording in this window; try again when it has stopped.",
    };
  }
  const chosen = choosePane(command.pane, sessionId, panes, { width: window.innerWidth, height: window.innerHeight });
  if ("error" in chosen) return { ok: false, ...chosen, panes: rows(panes) };
  const seconds = Number(command.max_duration);
  if (!command.path || !(seconds > 0)) return { ok: false, reason_code: "recording_failed", error: "the recording request is incomplete" };
  // A result nobody collected belongs to an earlier recording.
  if (finished?.sessionId === sessionId) finished = null;
  active = await begin(bridge, chosen.pane, sessionId, command.path, seconds);
  return {
    ok: true,
    recording: { pane: active.pane, width: active.width, height: active.height, fps: active.fps, max_duration: seconds },
  };
}
