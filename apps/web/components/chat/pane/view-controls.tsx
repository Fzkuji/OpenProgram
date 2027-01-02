"use client";

/**
 * ViewControls — the column of buttons at the top-right of the chat pane,
 * modelled on Obsidian's per-pane controls:
 *
 *   1. a perspective toggle (transcript ⇄ session context DAG), whose
 *      tooltip names the CURRENT perspective and what a click does;
 *   2. focus mode: full screen for the session pane, the one button for
 *      both perspectives (lib/tabs/canvas/canvas-fullscreen.ts);
 *   3. a `…` overflow menu with the session-level actions.
 *
 * Left of the column, in the conversation perspective, is the dock for
 * the conversation's floating web preview: the graph's side column
 * (dag/panels/tools.css .dag-side-column) holding only the preview's
 * place, so the preview sits in the top-right corner in both
 * perspectives and moves between the two docks as they swap.
 *
 * The overflow menu (session-actions-menu.tsx) is a second entry point for the actions the Recents
 * row already offers (`components/sidebar/sessions/conv-menu.tsx`), plus
 * "Copy conversation" (lib/chat/copy-conversation.ts), which only this menu
 * has. "Move to group" and "New group" are deliberately left out: they
 * need the cross-session group list, which is the sidebar's job.
 *
 * Perspective state is per center tab (`CenterTab.dagView`) and flips
 * on click before anything is fetched — both surfaces stay mounted, so
 * the swap is a `display` change with no load.
 */

import { memo, useEffect, useState, useSyncExternalStore } from "react";

import { HoverTip, TipBody } from "@/components/ui/tooltip";
import { PipDockSlot } from "@/components/center-tabs/pip/pip-dock-slot";
import { SessionActionsMenu } from "@/components/chat/pane/session-actions-menu";
import { SolarIcon } from "@/components/solar-icons";
import { useTranslation } from "@/lib/i18n";
import { useCenterTabs, type CenterTab } from "@/lib/tabs/center-tabs-store";
import {
  canvasFullscreen,
  setCanvasFullscreen,
  subscribeCanvasFullscreen,
} from "@/lib/tabs/canvas/canvas-fullscreen";

/** A draft session has no server-side row yet: nothing to rename, pin,
 *  link to or delete, so its strip has no `…` menu. The graph's zoom column
 *  starts below the strip and asks the same (dag-view.tsx). */
export function hasSessionMenu(tab: CenterTab | undefined): boolean {
  return tab?.kind === "session" && !!tab.sessionId && !tab.draft;
}

// Memoized: the shell redraws on every tab and route change, and this takes no part in those.
export const ViewControls = memo(function ViewControls({
  tabId: boundTabId,
  sessionId: boundSessionId,
  showPipDock = true,
}: {
  /** Bind controls to a specific center tab (used by split PeerSessionPane). */
  tabId?: string;
  /** Explicit session id override for a bound split pane. */
  sessionId?: string | null;
  /** Whether to render the floating PiP dock slot beside the controls. */
  showPipDock?: boolean;
} = {}) {
  const { text } = useTranslation();
  const tabSig = useCenterTabs((s) => {
    const id = boundTabId ?? s.activeId;
    const found = id ? s.tabs.find((x) => x.id === id) : undefined;
    if (!id || !found || found.kind !== "session") return "";
    return `${id}\0${found.dagView ? "1" : ""}\0${hasSessionMenu(found) ? "1" : ""}\0${found.sessionId ?? ""}`;
  });
  const setActive = useCenterTabs((s) => s.setActive);
  const setTabDagView = useCenterTabs((s) => s.setTabDagView);
  const full = useSyncExternalStore(subscribeCanvasFullscreen, canvasFullscreen, () => false);
  const [menuOpen, setMenuOpen] = useState(false);
  const sessionTab = tabSig !== "";
  // Full screen is the session pane's: another kind of tab coming to the
  // front, or every tab closing, ends it.
  useEffect(() => {
    if (!boundTabId && full && !sessionTab) setCanvasFullscreen(false);
  }, [boundTabId, full, sessionTab]);

  // Only session tabs have a perspective / session actions. File, web
  // and new-tab panes render their own chrome.
  if (!sessionTab) return null;

  const [targetTabId, dagFlag, savedFlag, tabSessionRaw] = tabSig.split("\0");
  const dagView = dagFlag === "1";
  const saved = savedFlag === "1";
  const sessionId = boundSessionId !== undefined ? boundSessionId : (tabSessionRaw || null);

  const toggleLabel = dagView
    ? text(
        "Current view: context graph. Click to switch to the conversation view.",
        "当前为上下文图视图，点击切换到对话视图",
      )
    : text(
        "Current view: conversation. Click to switch to the context graph view.",
        "当前为对话视图，点击切换到上下文图视图",
      );

  /* ---- session actions (same WS verbs the Recents menu uses) ------ */

  return (
    <>
    {showPipDock && !dagView ? (
      <div className="dag-side-column chat-side-column">
        <PipDockSlot sessionId={sessionId} />
      </div>
    ) : null}
    <div className="chat-view-controls" data-menu-open={saved && menuOpen ? "true" : undefined}>
      {/* The context graph is for the full view; the way back out of it stays. */}
      <HoverTip label={toggleLabel} side="bottom">
        <button
          type="button"
          data-technical={dagView ? undefined : ""}
          className="chat-view-control-btn"
          id={boundTabId ? undefined : "sessionPerspectiveToggle"}
          data-session-id={sessionId}
          data-tab-id={targetTabId}
          aria-label={toggleLabel}
          aria-pressed={dagView}
          onClick={() => {
            if (boundTabId && useCenterTabs.getState().activeId !== boundTabId) setActive(boundTabId);
            setTabDagView(targetTabId, !dagView);
          }}
        >
          <SolarIcon name={dagView ? "git-graph" : "chat-round-line"} size={16} />
        </button>
      </HoverTip>

      <HoverTip
        label={full
          ? <TipBody title={text("Leave full screen", "退出全屏")} detail="Esc" />
          : <TipBody title={text("Full screen", "全屏")} detail={text("Hide the sidebars and other panes", "隐藏侧栏和其他面板")} />}
        side="bottom"
      >
        <button
          type="button"
          className="chat-view-control-btn"
          aria-label={full ? text("Leave full screen", "退出全屏") : text("Full screen", "全屏")}
          aria-pressed={full}
          aria-keyshortcuts={full ? "Escape" : undefined}
          onClick={(event) => {
            if (boundTabId && useCenterTabs.getState().activeId !== boundTabId) setActive(boundTabId);
            const sourcePane = event.currentTarget.closest<HTMLElement>("[data-center-tab-id]");
            setCanvasFullscreen(!full, sourcePane);
          }}
        >
          <SolarIcon name={full ? "quit-full-screen-square" : "full-screen-square"} size={16} />
        </button>
      </HoverTip>

      {saved ? (
        <SessionActionsMenu
          tip={text("Session actions", "对话操作")}
          sessionId={boundTabId ? sessionId : undefined}
          onOpenChange={setMenuOpen}
        >
          <button
            type="button"
            className="chat-view-control-btn"
            aria-label={text("Session actions", "对话操作")}
          >
            <SolarIcon name="menu-dots" size={16} />
          </button>
        </SessionActionsMenu>
      ) : null}

    </div>
    </>
  );
});
