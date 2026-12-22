"use client";

import { create } from "zustand";
import { followNativeWindow } from "../../chat/resources/session-resources.ts";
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
};

export const useNativeWindows = create<{ windows: Record<string, NativeWindow> }>(() => ({
  windows: {},
}));

const activeControlSessions = new Set<string>();
const hydratingWindows = new Map<string, { epoch: number; promise: Promise<NativeWindow | null> }>();
const hydratedEpoch = new Map<string, number>();
const installedTargets = new WeakSet<object>();
let connectionEpoch = 0;
let watchedSessionId: string | null = null;
let watchedFetcher: ((url: string, init?: RequestInit) => Promise<unknown>) | undefined;

export function resetNativeWindowStore(): void {
  useNativeWindows.setState({ windows: {} });
  activeControlSessions.clear();
  hydratingWindows.clear();
  hydratedEpoch.clear();
  connectionEpoch = 0;
  watchedSessionId = null;
  watchedFetcher = undefined;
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
  if (!data || typeof data !== "object") return null;
  const item = data as Record<string, unknown>;
  if (typeof item.session_id !== "string" || !item.session_id
      || !Number.isInteger(item.window_id) || typeof item.app_name !== "string"
      || !Number.isInteger(item.sequence)) return null;
  const next: NativeWindow = {
    sessionId: item.session_id,
    executionId: typeof item.execution_id === "string" ? item.execution_id : "",
    windowId: item.window_id as number,
    ...(typeof item.pid === "number" ? { pid: item.pid } : {}),
    appName: item.app_name,
    ...(typeof item.window_title === "string" && item.window_title ? { windowTitle: item.window_title } : {}),
    sequence: item.sequence as number,
    hasFrame: item.has_frame === true,
  };
  const previousEpoch = hydratedEpoch.get(next.sessionId);
  const previous = useNativeWindows.getState().windows[next.sessionId];
  // Within the same connection epoch, ignore repeated or out-of-order events;
  // across a new epoch (e.g. a restarted Worker whose sequence resets to 1), accept the new sequence.
  if (previous && previousEpoch === connectionEpoch && previous.sequence >= next.sequence) {
    return previous;
  }
  hydratedEpoch.set(next.sessionId, connectionEpoch);
  useNativeWindows.setState(state => ({ windows: { ...state.windows, [next.sessionId]: next } }));
  followNativeWindow(next.sessionId, next.windowId);
  return next;
}

/** Recover the conversation's latest operated native window for the current connection epoch. */
export async function hydrateNativeWindow(
  sessionId: string,
  get?: (url: string, init?: RequestInit) => Promise<unknown>,
  opts?: { force?: boolean },
): Promise<NativeWindow | null> {
  if (!sessionId) return null;
  const force = opts?.force === true;
  const cached = useNativeWindows.getState().windows[sessionId];
  if (!force && cached && hydratedEpoch.get(sessionId) === connectionEpoch) return cached;
  const startEpoch = connectionEpoch;
  const inflight = hydratingWindows.get(sessionId);
  if (inflight && inflight.epoch === startEpoch) return inflight.promise;
  const beforeSeq = hydratedEpoch.get(sessionId) === startEpoch ? (cached?.sequence ?? -1) : -1;
  const run = async (): Promise<NativeWindow | null> => {
    try {
      const send = get ?? (await import("../../net/fetch-client.ts")).jsonFetch;
      const data = await send(
        `/api/session/${encodeURIComponent(sessionId)}/native-window`,
        { cache: "no-store" },
      ) as { window?: unknown } | null;
      if (connectionEpoch !== startEpoch) {
        return useNativeWindows.getState().windows[sessionId] ?? null;
      }
      if (!data || typeof data !== "object" || !data.window) {
        const hadSameEpochLiveUpdate =
          hydratedEpoch.get(sessionId) === startEpoch
          && (useNativeWindows.getState().windows[sessionId]?.sequence ?? -1) > beforeSeq;
        hydratedEpoch.set(sessionId, startEpoch);
        if (!hadSameEpochLiveUpdate) {
          useNativeWindows.setState((state) => {
            if (!state.windows[sessionId]) return state;
            const nextWindows = { ...state.windows };
            delete nextWindows[sessionId];
            return { windows: nextWindows };
          });
        }
        return useNativeWindows.getState().windows[sessionId] ?? null;
      }
      const ingested = ingestNativeWindow(data.window);
      hydratedEpoch.set(sessionId, startEpoch);
      return ingested;
    } catch {
      return useNativeWindows.getState().windows[sessionId] ?? null;
    }
  };
  const promise = run();
  const entry = { epoch: startEpoch, promise };
  hydratingWindows.set(sessionId, entry);
  void promise.finally(() => {
    if (hydratingWindows.get(sessionId) === entry) {
      hydratingWindows.delete(sessionId);
    }
  });
  return promise;
}

/** Track the active conversation so switching or reconnecting hydrates its native window preview. */
export function watchNativeWindowSession(
  sessionId: string | null,
  get?: (url: string, init?: RequestInit) => Promise<unknown>,
): void {
  watchedSessionId = sessionId || null;
  watchedFetcher = get;
  if (!watchedSessionId) return;
  const staleEpoch = hydratedEpoch.get(watchedSessionId) !== connectionEpoch;
  if (!useNativeWindows.getState().windows[watchedSessionId] || staleEpoch) {
    void hydrateNativeWindow(watchedSessionId, get, { force: staleEpoch });
  }
}

/** Cache-busted address of the latest frame the Agent saw of this window. */
export function nativeWindowFrameUrl(operated: NativeWindow): string | null {
  if (!operated.hasFrame) return null;
  const session = encodeURIComponent(operated.sessionId);
  return `/api/session/${session}/native-window/frame?window_id=${operated.windowId}&v=${operated.sequence}`;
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
 *  an overlay already up still comes down. */
function showNativeControl(data: unknown): void {
  const control = data as Partial<NativeControl> | null;
  if (!control || typeof control.session_id !== "string" || !control.session_id || !Number.isInteger(control.window_id)) return;
  if (control.active === true) {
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
    if (connected === false) {
      connectionEpoch += 1;
      return;
    }
    if (connected === true) {
      connectionEpoch += 1;
      if (watchedSessionId) {
        void hydrateNativeWindow(watchedSessionId, watchedFetcher, { force: true });
      }
    }
  });
}

installNativeWindowBridge();
