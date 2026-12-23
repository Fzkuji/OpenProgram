"use client";

import { useLayoutEffect, useState } from "react";
import { useShallow } from "zustand/react/shallow";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { useCanvasOverview } from "@/lib/tabs/canvas/canvas-overview";
import { useNativeWindows } from "@/lib/browser/control/native-window-store";
import { useUsedApplications } from "@/lib/chat/resources/used-applications";
import { useTerminalResources } from "@/lib/desktop/terminal-resources";
import { pipHostMode, useWebTabPip } from "@/lib/browser/web-tab/web-tab-pip-store";
import {
  APPLICATION_TARGET, NATIVE_WINDOW_TARGET, TERMINAL_TARGET, usePreviewSelection,
} from "@/lib/chat/resources/session-resources";

/** Frames and dock read the same decision. No renderer claims ownership
 * after commit. The web binding can outlive visibility (including in splits). */
export function usePreviewController() {
  const tabs = useCenterTabs(s => s.tabs);
  const activeId = useCenterTabs(s => s.activeId);
  const groups = useCenterTabs(s => s.groups);
  const splitWebTabId = useCenterTabs(s => s.splitWebTabId);
  const overview = useCanvasOverview(s => s.mode !== null);
  const tabId = useWebTabPip(s => s.tabId);
  const ownerTabId = useWebTabPip(s => s.ownerTabId);
  const ownerSessionId = useWebTabPip(s => s.ownerSessionId);
  const owner = tabs.find(tab => tab.id === activeId && tab.kind === "session");
  const sessionId = owner?.kind === "session" ? owner.sessionId || null : null;
  const app = usePreviewSelection(sessionId);
  const page = usePreviewSelection(ownerSessionId);
  const { target } = app;
  // Ownership depends on window identity. Only the desktop surface reads
  // the image sequence, so a new frame cannot rerender the dock or page.
  const appWindow = useNativeWindows(useShallow(s => {
    if (overview || !sessionId || !target?.startsWith(NATIVE_WINDOW_TARGET)) return null;
    const operated = s.windows[sessionId];
    if (!operated || NATIVE_WINDOW_TARGET + operated.windowId !== target) return null;
    const { windowId, pid, appName, windowTitle } = operated;
    return { sessionId, windowId, pid, appName, windowTitle };
  }));
  const used = useUsedApplications(s => sessionId && target?.startsWith(APPLICATION_TARGET)
    ? s.applications[sessionId] : undefined);
  const terminal = useTerminalResources(s => target?.startsWith(TERMINAL_TARGET)
    ? s.rows[target.slice(TERMINAL_TARGET.length)] : undefined);
  const shownTerminal = terminal && sessionId && terminal.session_ids.includes(sessionId)
    && terminal.status === "running" ? terminal : null;
  const application = used && APPLICATION_TARGET + used.instanceId === target ? used : null;
  const tab = tabs.find(item => item.id === tabId && item.kind === "web");
  const pageVisible = tab && !page.pref?.hidden && !page.target
    && pipHostMode(tabId, ownerTabId, { tabs, activeId, groups, splitWebTabId }) === "chat";
  const kind = overview ? null : appWindow || shownTerminal || application ? "app" : pageVisible ? "page" : null;
  const expanded = !!(kind === "app" ? app : page).pref?.expanded;
  const visibleOwner = kind === "app" ? sessionId : kind === "page" ? ownerSessionId : null;
  const paneSet = groups.map(group => group.visibleIds.join(",")).join("|");
  return {
    activeId, paneSet, kind, expanded, visibleOwner,
    app: { ...app, sessionId, owner, appWindow, shownTerminal, application },
    page: { ...page, tab, tabId, ownerTabId, ownerSessionId },
  };
}

/** PipFrame measures a newly bound slot before paint. A split can keep
 * that slot mounted without layout. Watch for it disappearing or returning. */
export function usePreviewDock(live: boolean, expanded: boolean, sessionId: string | null) {
  const docked = useWebTabPip(s => s.docked);
  const dockSlot = useWebTabPip(s => live && !expanded && s.dockSlot?.sessionId === sessionId
    ? s.dockSlot.element : null);
  const [hidden, setHidden] = useState<HTMLElement | null>(null);
  useLayoutEffect(() => {
    if (!dockSlot) return;
    const ro = new ResizeObserver(([entry]) => {
      const { width, height } = entry.contentRect;
      setHidden(width > 0 && height > 0 ? null : dockSlot);
    });
    ro.observe(dockSlot);
    return () => ro.disconnect();
  }, [dockSlot]);
  return { dockSlot, dockedHere: docked && !!dockSlot && hidden !== dockSlot };
}
