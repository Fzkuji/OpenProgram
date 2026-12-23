"use client";

import { useBranchLists } from "@/lib/chat/branch-lists";
import { useEffect } from "react";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { ownerOnCanvas, useWebTabPip } from "@/lib/browser/web-tab/web-tab-pip-store";
import { pipMotionAllowed } from "@/lib/browser/web-tab/web-tab-pip-motion";
import {
  followPreviewBinding,
  getPreviewPreference,
  hideResourcePreview,
  recoverSessionResources,
  resourcesAreCurrent,
  setShownResourceSessions,
  setBrowserConnection,
  previewResource,
  previewTabId,
  useBrowserResourceStore,
  viewedBranchFor,
} from "@/lib/chat/resources/session-resources";
import { isLocalConversation } from "@/lib/chat/run/local-running";
import { onChanged } from "@/lib/net/ws/changes";
import { useStartupReady } from "@/lib/net/use-startup-ready";
import { useSessionStore } from "@/lib/session-store";
import { closedHiddenPageTabs } from "@/lib/browser/web-tab/web-page-management";
import { desktopBridge, wakeShownWebViews } from "@/lib/desktop/desktop-bridge";
import {
  clearYieldingOnDisconnect,
  settlePendingClose,
  useBrowserControlStore,
} from "@/lib/browser/control/browser-control";

export { recoverSessionResources };

/** The Worker's topic for a conversation's resources list. */
export const CONVERSATION_RESOURCES = "conversation.resources";

type PreviewBinding = { tabId: string; ownerTabId: string };
type ProjectionTabs = readonly { id: string; kind: string; sessionId?: string }[];

/** The Page a conversation previews: its follow target, else the Page it
 *  last floated in this run. */
function sessionPreview(sessionId: string, tabs: ProjectionTabs): PreviewBinding | null {
  const branchId = useBrowserResourceStore.getState().viewedBranch[sessionId] ?? null;
  const binding = followPreviewBinding(sessionId, branchId, tabs);
  if (binding) return binding;
  const pref = getPreviewPreference(sessionId, branchId);
  const savedTabId = !branchId && !pref.hidden && !pref.targetId
    ? useWebTabPip.getState().previews[sessionId] : null;
  const owner = tabs.find(tab => tab.kind === "session" && tab.sessionId === sessionId);
  if (savedTabId && owner && tabs.some(tab => tab.id === savedTabId)) {
    return { tabId: savedTabId, ownerTabId: owner.id };
  }
  return null;
}

/** Conversations in the other panes of the focused window's split. */
export function besidePaneSessions(
  sessionId: string | null,
  tabs: ProjectionTabs,
  center: { activeId: string | null; groups: readonly { memberIds: string[]; visibleIds: string[] }[] } = useCenterTabs.getState(),
): string[] {
  const activeId = center.activeId;
  if (!activeId) return [];
  const group = center.groups.find(item => item.memberIds.includes(activeId));
  if (!group) return [];
  const out: string[] = [];
  for (const paneId of group.visibleIds) {
    if (paneId === activeId) continue;
    const other = tabs.find(tab => tab.id === paneId && tab.kind === "session")?.sessionId;
    if (other && other !== sessionId && !out.includes(other)) out.push(other);
  }
  return out;
}

export function applyFollowPreview(
  sessionId: string | null,
  tabs: ProjectionTabs,
): PreviewBinding | null {
  if (!sessionId) return null;
  const pip = useWebTabPip.getState();
  const show = (binding: PreviewBinding, owner: string) => {
    if (pip.tabId !== binding.tabId || pip.ownerTabId !== binding.ownerTabId || pip.ownerSessionId !== owner) {
      pip.show(binding.tabId, binding.ownerTabId);
    }
    return binding;
  };
  const own = sessionPreview(sessionId, tabs);
  if (own) return show(own, sessionId);
  // The focused pane has no preview of its own. Another pane's preview
  // stays while that pane is on screen beside it, and one a pane beside it
  // has comes up (after a restart, say), whichever pane has focus.
  if (pip.tabId && pip.ownerTabId && pip.ownerSessionId !== sessionId
    && ownerOnCanvas(pip.ownerTabId)) return null;
  for (const other of besidePaneSessions(sessionId, tabs)) {
    const binding = sessionPreview(other, tabs);
    if (binding) return show(binding, other);
  }
  if (pip.tabId) pip.hide();
  return null;
}

/** Float a page again after the user closed its preview. Closing hid the preview for the
 *  conversation; showing it again undoes that, or the projection hides the page at once.
 *  It unfolds out of the composer's web page chip (web-tab-pip-motion.ts). */
export function restorePagePreview(tabId: string, ownerTabId: string): void {
  if (useWebTabPip.getState().motion) return;
  const sessionId = useCenterTabs.getState().tabs.find(tab => tab.id === ownerTabId)?.sessionId;
  if (sessionId) {
    // The chip names a specific page. Restoring the last follow target
    // instead may reopen a desktop window over the requested page.
    const branch = viewedBranchFor(sessionId);
    const page = Object.values(useBrowserResourceStore.getState().rows).find(row =>
      row.scopeSessionId === sessionId && (row.branchId ?? null) === branch && previewTabId(row) === tabId);
    previewResource(sessionId, branch, page?.id ?? `tab:${tabId}`);
  }
  useWebTabPip.getState().show(tabId, ownerTabId);
  if (pipMotionAllowed()) useWebTabPip.setState({ motion: "unfolding" });
}

/** Close the floating preview: it folds into the composer's web page chip
 *  first (components/center-tabs/pip/web-tab-pip.tsx), then closes with
 *  closePagePreview. The page stays in the background for restorePagePreview. */
export function hidePagePreview(): void {
  const pip = useWebTabPip.getState();
  if (pip.motion === "folding") return;
  if (pip.motion === "unfolding") return closePagePreview();
  if (pip.tabId && pipMotionAllowed() && document.querySelector('[data-pip="true"]')) {
    const session = pip.ownerSessionId;
    const branchId = session ? viewedBranchFor(session) : null;
    const targetId = session ? getPreviewPreference(session, branchId).targetId : null;
    useWebTabPip.setState({ motion: "folding", closing: { branchId, targetId } });
    return;
  }
  closePagePreview();
}

/** Close the floating preview at once. */
export function closePagePreview(): void {
  const { ownerSessionId: session, closing, hide } = useWebTabPip.getState();
  if (session) {
    const branch = viewedBranchFor(session);
    if (closing && (closing.branchId !== branch || closing.targetId !== getPreviewPreference(session, branch).targetId)) {
      useWebTabPip.setState({ motion: null, closing: null });
      return;
    }
    hideResourcePreview(session, branch);
  }
  hide();
}

export function applyBrowserConnection(connected: boolean): void {
  setBrowserConnection(connected);
  if (!connected) clearYieldingOnDisconnect();
}

/** The branch list each conversation's resources were last read for. */
const branchesRead = new Map<string, string>();

/** Read the resources of the conversations on screen now, and again when
 *  the Worker says one of them changed (`conversation.resources`, keyed by
 *  conversation; host/resources/conversation_changes.py), never on a timer.
 *  A hidden window holds what changed and reads it once it shows; reads
 *  that are asked for while one is out run once after it. Returns the stop. */
export function readShownResourcesOnChange(
  sessions: readonly string[],
  read: (sessionId: string) => Promise<void> = recoverSessionResources,
): () => void {
  let disposed = false;
  let running = false;
  const wanted = new Set<string>();
  const held = new Set<string>();
  const hidden = () => document.visibilityState === "hidden";
  async function drain() {
    if (running) return;
    running = true;
    while (!disposed && wanted.size) {
      const ids = sessions.filter(id => wanted.has(id));
      wanted.clear();
      for (const id of ids) {
        if (disposed) break;
        try {
          await read(id);
        } catch {
          /* snapshot recovery is optional */
        }
      }
    }
    running = false;
  }
  function want(ids: readonly string[]) {
    if (disposed || !ids.length) return;
    if (hidden()) {
      for (const id of ids) held.add(id);
      return;
    }
    for (const id of ids) wanted.add(id);
    void drain();
  }
  const off = onChanged(CONVERSATION_RESOURCES, keys => {
    want(keys === null ? sessions : sessions.filter(id => keys.includes(id)));
  });
  const onVisible = () => {
    if (hidden()) return;
    held.clear();
    want(sessions);
  };
  // Coming back to a conversation nothing changed in does not read again.
  // One on another computer is read: its changes may not be told here.
  const { conversations } = useSessionStore.getState();
  want(sessions.filter(id => !resourcesAreCurrent(id) || !isLocalConversation(id, conversations)));
  document.addEventListener("visibilitychange", onVisible);
  return () => {
    disposed = true;
    off();
    document.removeEventListener("visibilitychange", onVisible);
  };
}

/** Window-level projection: follow PiP, snapshot recovery, disconnect. One owner. */
export function BrowserResourceProjection({ sessionId }: { sessionId: string | null }) {
  const tabs = useCenterTabs(s => s.tabs);
  const preferences = useBrowserResourceStore(s => s.preferences);
  const followEpoch = useBrowserResourceStore(s => s.followEpoch);
  const viewedBranch = useBrowserResourceStore(s => s.viewedBranch);
  const rows = useBrowserResourceStore(s => s.rows);
  const pendingCloses = useBrowserControlStore(s => s.pendingCloses);
  // The first read of a start waits for the conversation, unless the right
  // sidebar shows the resources.
  const started = useStartupReady();
  const panelShown = useSessionStore(s => s.rightDock.open && s.rightDock.view === "resources");
  const settled = started || panelShown;

  const besideKey = useCenterTabs(s => besidePaneSessions(sessionId, s.tabs, s).join("\n"));

  useEffect(() => {
    applyFollowPreview(sessionId, tabs);
  }, [sessionId, tabs, preferences, followEpoch, viewedBranch, besideKey, rows]);

  useEffect(() => {
    settlePendingClose(id => useCenterTabs.getState().closeTab(id));
  }, [rows, pendingCloses]);

  useEffect(() => {
    const store = useCenterTabs.getState();
    for (const id of closedHiddenPageTabs(store.tabs, store.groups)) store.closeTab(id);
  }, [rows, tabs]);

  useEffect(() => {
    if (!sessionId) return;
    // The panes beside the focused one can float a preview too. The
    // focused conversation goes last, so its snapshot is the freshest.
    const sessions = [...(besideKey ? besideKey.split("\n") : []), sessionId];
    setShownResourceSessions(sessions);
    // Read once the conversation is there, one read covers its arrival, its
    // branch list and what changed meanwhile.
    if (!settled) return;
    return readShownResourcesOnChange(sessions);
  }, [settled, sessionId, besideKey]);

  // The pages of a conversation that has come on screen get their views
  // now, so each is loaded by the time it is opened. `rows` is here because
  // a page may be listed by a conversation other than the one that opened it.
  useEffect(() => {
    const bridge = desktopBridge();
    if (sessionId && bridge) wakeShownWebViews(bridge);
  }, [sessionId, besideKey, rows, tabs]);

  useEffect(() => {
    const onConnection = (event: Event) => {
      const connected = (event as CustomEvent<{ connected?: boolean }>).detail?.connected;
      if (typeof connected === "boolean") applyBrowserConnection(connected);
    };
    // A conversation's branch list arrives with it and again as the answer
    // to `list_branches`; the resources are read once for the same list.
    const offBranches = useBranchLists.subscribe(({ lists }, before) => {
      const list = sessionId ? lists[sessionId] : undefined;
      if (!sessionId || !list || list === before.lists[sessionId]) return;
      const readFor = branchesRead.get(sessionId);
      branchesRead.set(sessionId, list.signature);
      // The read at its opening answers the first list, unless it failed;
      // while it is out, asking again shares it.
      if (readFor === list.signature || (readFor === undefined && resourcesAreCurrent(sessionId))) return;
      if (!settled) return;
      void recoverSessionResources(sessionId).catch(() => { branchesRead.set(sessionId, ""); });
    });
    window.addEventListener("op:browser-connection", onConnection);
    return () => {
      window.removeEventListener("op:browser-connection", onConnection);
      offBranches();
    };
  }, [settled, sessionId]);

  return null;
}
