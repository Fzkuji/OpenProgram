"use client";

import { create } from "zustand";
import { followNativeWindow, restoreNativeWindowFollow, viewedBranchFor } from "../../chat/resources/session-resources.ts";
import type { NativeActionCue, NativeControl } from "../../desktop/bridge/bridge-api.ts";
import { showActionsEnabled } from "./browser-control.ts";

/** The native app window an Agent last operated in a conversation. */
export type NativeWindow = {
  sessionId: string;
  executionId: string;
  windowId: number;
  pid?: number;
  appName: string;
  windowTitle?: string;
  sequence: number;
  hasFrame: boolean;
  /** The capture changes independently of the window observation sequence. */
  frameId?: string;
  connectionEpoch: number;
};

export const useNativeWindows = create<{ windows: Record<string, NativeWindow> }>(() => ({
  windows: {},
}));

const activeControlSessions = new Set<string>();
const hydratingWindows = new Map<string, { controller: AbortController; promise: Promise<NativeWindow | null> }>();
const installedTargets = new WeakSet<object>();
let connectionEpoch = 0;
/** Conversations without a window as this connection opened them: from then
 *  on the socket tells of one. */
const withoutWindow = new Set<string>();
type WindowFetcher = (url: string, init?: RequestInit) => Promise<unknown>;
let watch: { sessionId: string; get?: WindowFetcher; epoch: number } | null = null;

function advanceConnectionEpoch(): void {
  connectionEpoch++;
  withoutWindow.clear();
  const pending = [...hydratingWindows.values()];
  hydratingWindows.clear();
  for (const { controller } of pending) controller.abort();
}

export function resetNativeWindowStore(): void {
  advanceConnectionEpoch();
  useNativeWindows.setState({ windows: {} });
  activeControlSessions.clear();
  watch = null;
}

/** Resolve which conversation's native window preview is currently on screen:
 *  the focused center session tab (including split-canvas session panes),
 *  skipping unsaved draft tabs and falling back to `currentSessionId` when a
 *  non-session tab or direct `/s/<id>` route is active. */
export function resolveWatchedNativeWindowSession(
  tabs: readonly { id: string; kind: string; sessionId?: string | null; draft?: boolean }[],
  activeId: string | null,
  currentSessionId: string | null,
): string | null {
  const activeTab = activeId ? tabs.find((tab) => tab.id === activeId) : undefined;
  if (activeTab?.kind === "session") {
    if (activeTab.draft) return null;
    if (activeTab.sessionId) return activeTab.sessionId;
  }
  return currentSessionId || null;
}

export function ingestNativeWindow(data: unknown): NativeWindow | null {
  return recordNativeWindow(data);
}

function recordNativeWindow(
  data: unknown,
  recovery?: { sessionId: string; branchId: string | null },
): NativeWindow | null {
  if (!data || typeof data !== "object") return null;
  const item = data as Record<string, unknown>;
  if (typeof item.session_id !== "string" || !item.session_id
      || !Number.isInteger(item.window_id) || typeof item.app_name !== "string"
      || !Number.isInteger(item.sequence)) return null;
  if (recovery && item.session_id !== recovery.sessionId) return null;
  const next: NativeWindow = {
    sessionId: item.session_id,
    executionId: typeof item.execution_id === "string" ? item.execution_id : "",
    windowId: item.window_id as number,
    ...(typeof item.pid === "number" ? { pid: item.pid } : {}),
    appName: item.app_name,
    ...(typeof item.window_title === "string" && item.window_title ? { windowTitle: item.window_title } : {}),
    sequence: item.sequence as number,
    hasFrame: item.has_frame === true,
    ...(typeof item.frame_id === "string" && item.frame_id ? { frameId: item.frame_id } : {}),
    connectionEpoch,
  };
  const previous = useNativeWindows.getState().windows[next.sessionId];
  // Within the same connection epoch, ignore repeated or out-of-order events;
  // across a new epoch (e.g. a restarted Worker whose sequence resets to 1), accept the new sequence.
  if (previous?.connectionEpoch === connectionEpoch && previous.sequence >= next.sequence) {
    return previous;
  }
  useNativeWindows.setState(state => ({ windows: { ...state.windows, [next.sessionId]: next } }));
  if (recovery) restoreNativeWindowFollow(next.sessionId, recovery.branchId, next.windowId, previous?.windowId);
  else followNativeWindow(next.sessionId, next.windowId);
  return next;
}

/** Recover the conversation's latest operated native window for the current connection epoch. */
export async function hydrateNativeWindow(
  sessionId: string,
  get?: WindowFetcher,
  opts?: { force?: boolean },
): Promise<NativeWindow | null> {
  if (!sessionId) return null;
  const force = opts?.force === true;
  const cached = useNativeWindows.getState().windows[sessionId];
  if (!force && cached?.connectionEpoch === connectionEpoch) return cached;
  if (!force && !cached && withoutWindow.has(sessionId)) return null;
  const startEpoch = connectionEpoch;
  const branchId = viewedBranchFor(sessionId);
  const inflight = hydratingWindows.get(sessionId);
  if (inflight) return inflight.promise;
  const controller = new AbortController();
  const beforeSeq = cached?.connectionEpoch === startEpoch ? cached.sequence : -1;
  const run = async (): Promise<NativeWindow | null> => {
    try {
      const send = get ?? (await import("../../net/fetch-client.ts")).jsonFetch;
      if (controller.signal.aborted) return null;
      const data = await send(
        `/api/session/${encodeURIComponent(sessionId)}/native-window`,
        { cache: "no-store", signal: controller.signal },
      ) as { window?: unknown } | null;
      const current = useNativeWindows.getState().windows[sessionId];
      const liveUpdate = current?.connectionEpoch === startEpoch && current.sequence > beforeSeq;
      if (controller.signal.aborted || connectionEpoch !== startEpoch || liveUpdate) return current ?? null;
      if (!data || typeof data !== "object" || !data.window) {
        withoutWindow.add(sessionId);
        if (current) {
          const windows = { ...useNativeWindows.getState().windows };
          delete windows[sessionId];
          useNativeWindows.setState({ windows });
        }
        return null;
      }
      return recordNativeWindow(data.window, { sessionId, branchId });
    } catch (error) {
      if ((error as { status?: unknown } | null)?.status === 404 && !controller.signal.aborted) withoutWindow.add(sessionId);
      return useNativeWindows.getState().windows[sessionId] ?? null;
    }
  };
  const promise = run();
  const entry = { controller, promise };
  hydratingWindows.set(sessionId, entry);
  void promise.finally(() => {
    if (hydratingWindows.get(sessionId) === entry) {
      hydratingWindows.delete(sessionId);
    }
  });
  return promise;
}

function retireRead(sessionId: string): void {
  const pending = hydratingWindows.get(sessionId);
  hydratingWindows.delete(sessionId);
  pending?.controller.abort();
}

/** The shell tracks one focused conversation. A late cleanup must not
 * cancel a subsequent watch, including one of the same conversation. `told`
 * is false for one whose windows the socket may not tell of (another computer's). */
export function watchNativeWindowSession(sessionId: string | null, get?: WindowFetcher, told = true): () => void {
  if (watch && watch.sessionId !== sessionId) retireRead(watch.sessionId);
  // "No window" is an answer too: from then on the socket tells of one.
  const watched = watch?.sessionId === sessionId && watch?.epoch === connectionEpoch;
  const current = sessionId ? { sessionId, get, epoch: connectionEpoch } : null;
  watch = current;
  if (sessionId && !told) withoutWindow.delete(sessionId);
  if (sessionId && !watched) void hydrateNativeWindow(sessionId, get);
  return () => {
    if (!current || current !== watch) return;
    watch = null;
    retireRead(current.sessionId);
  };
}

/** Use the capture ID. A sequence-only observation also needs the
 * connection epoch that supplied the snapshot. */
export function nativeWindowFrameUrl(operated: NativeWindow): string | null {
  if (!operated.hasFrame) return null;
  const session = encodeURIComponent(operated.sessionId);
  const epoch = operated.frameId ? "" : `epoch=${operated.connectionEpoch}&`;
  const version = encodeURIComponent(operated.frameId ?? operated.sequence);
  return `/api/session/${session}/native-window/frame?${epoch}window_id=${operated.windowId}&v=${version}`;
}

/** Hand an Agent step's screen point to the desktop shell's agent cursor,
 *  unless the user turned action cues off. */
function cueNativeAction(data: unknown): void {
  const cue = data as Partial<NativeActionCue> | null;
  if (!cue || typeof cue.session_id !== "string" || !cue.session_id || ![cue.x, cue.y, cue.sequence, cue.at]
    .every((value) => typeof value === "number" && Number.isFinite(value))) return;
  if (!showActionsEnabled()) return;
  activeControlSessions.add(cue.session_id);
  window.openprogramDesktop?.nativeActionCue?.(cue as NativeActionCue);
}

/** Hand the controlled window's place to the desktop shell's control
 *  overlay. With action cues off, only the end of control goes through, so
 *  an overlay already up still comes down. The border of a display Live
 *  Control works on is no cue: it shows for as long as the session is on. */
function showNativeControl(data: unknown): void {
  const control = data as Partial<NativeControl> | null;
  if (!control || typeof control.session_id !== "string" || !control.session_id || !Number.isInteger(control.window_id)) return;
  if (control.active === true && !control.border) {
    if (!showActionsEnabled()) return;
    activeControlSessions.add(control.session_id);
  } else {
    activeControlSessions.delete(control.session_id);
  }
  window.openprogramDesktop?.nativeControl?.(control as NativeControl);
}

/** The conversation's turn is over: whatever control overlay it had comes
 *  down, whether or not the worker managed to report the end of control
 *  (a failed turn, a restarted worker, a dropped socket all skip it). */
export function endNativeControl(sessionId: string): void {
  if (!sessionId) return;
  activeControlSessions.delete(sessionId);
  if (typeof window === "undefined") return;
  window.openprogramDesktop?.nativeControl?.({
    session_id: sessionId, window_id: 0, active: false, app_name: "",
    frame: null, buttons: null, occluders: [],
  });
}

/** Eagerly install WebSocket, Show-actions, and reconnect listeners on `window`. */
export function installNativeWindowBridge(): void {
  if (typeof window === "undefined" || typeof window.addEventListener !== "function") return;
  if (installedTargets.has(window)) return;
  installedTargets.add(window);
  window.addEventListener("op:ws-message", (event) => {
    const detail = (event as CustomEvent<{ type?: string; data?: unknown }>).detail;
    if (detail?.type === "native.window") ingestNativeWindow(detail.data);
    if (detail?.type === "native.action") cueNativeAction(detail.data);
    if (detail?.type === "native.control") showNativeControl(detail.data);
  });
  window.addEventListener("op:browser-actions-changed", (event) => {
    const showActions = (event as CustomEvent<{ showActions?: boolean }>).detail?.showActions;
    if (showActions === false) {
      for (const sessionId of [...activeControlSessions]) {
        endNativeControl(sessionId);
      }
    }
  });
  window.addEventListener("op:browser-connection", (event) => {
    const connected = (event as CustomEvent<{ connected?: boolean }>).detail?.connected;
    if (typeof connected !== "boolean") return;
    advanceConnectionEpoch();
    if (connected && watch) void hydrateNativeWindow(watch.sessionId, watch.get, { force: true });
  });
}

installNativeWindowBridge();
