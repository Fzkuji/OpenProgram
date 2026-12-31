import { create } from "zustand";
import {
  browserConnectionOpen,
  listedBrowserResources,
  type BrowserControlState,
  type BrowserLastOperation,
  type SessionResource,
} from "../../chat/resources/session-resources.ts";
import { translateText } from "../../i18n/index.ts";

export type BrowserControlResource = {
  id: string;
  resourceId: string;
  tabId?: string | null;
  conversationSessionId: string;
  generation: number;
  controlState?: BrowserControlState;
};

type MarkerRecord = {
  operation: BrowserLastOperation;
  generation: number;
  expiresAt: number;
};

type BrowserControlStateStore = {
  showActions: boolean;
  history: Record<string, BrowserLastOperation[]>;
  markers: Record<string, MarkerRecord>;
  resumeError: Record<string, string>;
  /** The conversations whose run is going, kept by the session store
   *  (session-store/index.ts); null until it reports. */
  running: Record<string, true> | null;
};

const HISTORY_LIMIT = 20;
const MARKER_TTL_MS = 1800;

export const useBrowserControlStore = create<BrowserControlStateStore>(() => ({
  showActions: true,
  history: {},
  markers: {},
  resumeError: {},
  running: null,
}));

export function resetBrowserControl(): void {
  useBrowserControlStore.setState({
    showActions: true,
    history: {},
    markers: {},
    resumeError: {},
    running: null,
  });
}

/** The session store reports which conversations are running. */
export function setRunningConversations(ids: Iterable<string>): void {
  const running: Record<string, true> = {};
  for (const id of ids) running[id] = true;
  const prev = useBrowserControlStore.getState().running;
  if (prev && Object.keys(prev).length === Object.keys(running).length
    && Object.keys(running).every(id => prev[id])) return;
  useBrowserControlStore.setState({ running });
}

export function displayedControlState(resource: BrowserControlResource): BrowserControlState {
  const backend = resource.controlState || "unknown";
  return browserConnectionOpen() || backend === "closed" ? backend : "unknown";
}

function toControlResource(resource: BrowserControlResource | SessionResource): BrowserControlResource {
  const conversationSessionId = "conversationSessionId" in resource
    ? resource.conversationSessionId || ("scopeSessionId" in resource ? resource.scopeSessionId : undefined) || ("sessionId" in resource ? resource.sessionId : undefined)
    : "";
  return {
    id: resource.id,
    resourceId: resource.resourceId || resource.id,
    tabId: resource.tabId ?? null,
    conversationSessionId: conversationSessionId || "",
    generation: resource.generation || 0,
    controlState: resource.controlState,
  };
}

function notify(): void {
  if (typeof window === "undefined") return;
  window.dispatchEvent(new CustomEvent("op:browser-resource-ingested", { detail: {} }));
}

export function setControlNotice(resourceId: string, message: string): void {
  if (!resourceId) return;
  useBrowserControlStore.setState(state => ({
    resumeError: { ...state.resumeError, [resourceId]: message },
  }));
  notify();
}

export function revealPendingApproval(
  resource: BrowserControlResource | SessionResource,
): BrowserControlState {
  const row = toControlResource(resource);
  const shown = displayedControlState(row);
  if (shown !== "waiting") {
    setControlNotice(row.resourceId, translateText("Status changed. Try again", "状态已更新，请重试"));
    return shown;
  }
  const sessionId = row.conversationSessionId;
  if (!sessionId) {
    setControlNotice(row.resourceId, translateText("Status changed. Try again", "状态已更新，请重试"));
    return shown;
  }
  void Promise.all([
    import("../../session-store/index.ts"),
    import("../../tabs/center-tabs-store.ts"),
  ]).then(([{ useSessionStore }, { useCenterTabs }]) => {
    const title = useSessionStore.getState().conversations[sessionId]?.title || sessionId;
    const tabs = useCenterTabs.getState();
    const existing = tabs.tabs.find(tab => tab.kind === "session" && tab.sessionId === sessionId);
    if (existing) {
      if (tabs.activeId !== existing.id) tabs.setActive(existing.id);
    } else {
      tabs.openSessionTab(sessionId, title);
    }
    useSessionStore.getState().setCurrentConv(sessionId);
    useSessionStore.getState().focusComposer();
    if (typeof document === "undefined") return;
    const reveal = () => {
      const card = document.querySelector("[data-pending-decision-id], [data-composer-input-area]");
      if (card && "scrollIntoView" in card) {
        (card as HTMLElement).scrollIntoView({ block: "nearest" });
      }
      const focusable = card?.querySelector?.("button, [tabindex]:not([tabindex='-1'])") as HTMLElement | null;
      focusable?.focus?.();
    };
    if (typeof requestAnimationFrame === "function") requestAnimationFrame(reveal);
    else reveal();
  });
  return shown;
}

export function toggleShowActions(): boolean {
  const showActions = !useBrowserControlStore.getState().showActions;
  useBrowserControlStore.setState({
    showActions,
    markers: showActions ? useBrowserControlStore.getState().markers : {},
  });
  if (typeof window !== "undefined") {
    window.dispatchEvent(new CustomEvent("op:browser-actions-changed", {
      detail: { showActions },
    }));
  }
  notify();
  return showActions;
}

export function showActionsEnabled(): boolean {
  return useBrowserControlStore.getState().showActions;
}

function liveCueAllowed(input: {
  resourceId: string;
  generation: number;
  operation: BrowserLastOperation;
  controlState?: BrowserControlState;
  geometryRevision?: number;
}): boolean {
  const state = useBrowserControlStore.getState();
  const blocked = input.controlState === "yielding"
    || input.controlState === "paused"
    || input.controlState === "waiting"
    || input.controlState === "stop_unconfirmed"
    || input.controlState === "unknown";
  const failed = input.operation.phase === "failed" || input.operation.phase === "unknown";
  const point = input.operation.point;
  const viewport = !!point && typeof point.width === "number" && point.width > 0
    && typeof point.height === "number" && point.height > 0;
  const frame = typeof input.operation.frame_id === "string" && input.operation.frame_id.length > 0;
  const geometryOk = input.geometryRevision === undefined
    || input.operation.geometry_revision === input.geometryRevision;
  return !blocked && !failed && state.showActions && viewport && frame && geometryOk;
}

export function recordOperationCue(input: {
  resourceId: string;
  generation: number;
  operation: BrowserLastOperation;
  controlState?: BrowserControlState;
  geometryRevision?: number;
  now?: number;
  ttlMs?: number;
}): void {
  const state = useBrowserControlStore.getState();
  const history = [...(state.history[input.resourceId] || [])];
  const existing = history.findIndex(item => item.id === input.operation.id);
  const seenId = existing >= 0 || state.markers[input.resourceId]?.operation.id === input.operation.id;
  if (existing >= 0) history[existing] = input.operation;
  else {
    history.push(input.operation);
    if (history.length > HISTORY_LIMIT) history.shift();
  }
  const now = input.now ?? Date.now();
  const markers = { ...state.markers };
  const current = markers[input.resourceId];
  if (seenId) {
    if (current?.operation.id === input.operation.id) {
      markers[input.resourceId] = { ...current, operation: input.operation };
    }
  } else if (liveCueAllowed(input)) {
    markers[input.resourceId] = {
      operation: input.operation,
      generation: input.generation,
      expiresAt: now + (input.ttlMs ?? MARKER_TTL_MS),
    };
  } else if (current && (
    input.controlState === "yielding" || input.controlState === "paused"
    || input.controlState === "waiting"
    || input.controlState === "stop_unconfirmed" || input.operation.phase === "failed"
  )) {
    delete markers[input.resourceId];
  }
  useBrowserControlStore.setState({
    history: { ...state.history, [input.resourceId]: history },
    markers,
  });
}

export function clearMarkersForTab(tabId: string): void {
  const ids = new Set(
    listedBrowserResources()
      .filter(row => row.tabId === tabId)
      .map(row => row.resourceId)
      .filter((id): id is string => !!id),
  );
  if (ids.size === 0) return;
  const markers = { ...useBrowserControlStore.getState().markers };
  for (const id of ids) delete markers[id];
  useBrowserControlStore.setState({ markers });
}

export function operationHistory(resourceId: string): BrowserLastOperation[] {
  return [...(useBrowserControlStore.getState().history[resourceId] || [])];
}

export function liveOperationMarker(
  resourceId: string,
  opts: { generation?: number; now?: number } = {},
): BrowserLastOperation | null {
  const state = useBrowserControlStore.getState();
  if (!state.showActions) return null;
  const marker = state.markers[resourceId];
  if (!marker) return null;
  if (opts.generation !== undefined && marker.generation !== opts.generation) return null;
  if ((opts.now ?? Date.now()) >= marker.expiresAt) return null;
  return marker.operation;
}

export function controlResourceFromSession(row: SessionResource): BrowserControlResource | null {
  const conversationSessionId = row.conversationSessionId || row.scopeSessionId || row.sessionId;
  if (!row.resourceId || !conversationSessionId) return null;
  return {
    id: row.id,
    resourceId: row.resourceId,
    tabId: row.tabId,
    conversationSessionId,
    generation: row.generation || 0,
    controlState: row.controlState,
  };
}

export function resumeErrorFor(resourceId: string): string | undefined {
  return useBrowserControlStore.getState().resumeError[resourceId];
}

/** The control state as the interface shows it. The Agent operates a
 *  page only while its conversation's run is going: the backend keeps the
 *  page `active` after its last operation until it reconciles, and its
 *  in-between states (a run still stopping, a stop not yet confirmed) are
 *  that run winding down, so once the run has ended they all show as idle.
 *  A paused run holds nothing: the interface has no pausing of its own,
 *  only the Agent operating the page or not. */
export function presentedControlState(resource: BrowserControlResource): BrowserControlState {
  const state = displayedControlState(resource);
  if (state === "active" || state === "yielding" || state === "stop_unconfirmed") {
    const running = useBrowserControlStore.getState().running;
    return !running || running[resource.conversationSessionId] ? "active" : "idle";
  }
  if (state === "paused") return "idle";
  return state;
}

/** Whether the Agent holds the page: its edge glows and its cursor shows. */
export function agentHoldsPage(state: BrowserControlState | null | undefined): boolean {
  return state === "active";
}

export function browserTakeoverKind(
  state: BrowserControlState | null | undefined,
): "reveal" | "resume" | "yielding" | "retry" | "pause" | null {
  if (!state || state === "idle" || state === "closed") return null;
  if (state === "waiting") return "reveal";
  if (state === "paused") return "resume";
  if (state === "yielding") return "yielding";
  if (state === "stop_unconfirmed") return "retry";
  return "pause";
}

export function clearMarkersOnDisconnect(): void {
  useBrowserControlStore.setState({ markers: {} });
}

if (typeof window !== "undefined") {
  window.addEventListener("op:browser-geometry", (event: Event) => {
    const tabId = (event as CustomEvent<{ tabId?: string; windowId?: string; geometryRevision?: number }>).detail?.tabId;
    if (tabId) clearMarkersForTab(tabId);
  });
}
