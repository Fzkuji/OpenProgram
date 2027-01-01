"use client";

/**
 * Right Sidebar — React port of apps/web/public/html/_right-sidebar.html +
 * apps/web/public/js/shared/right-dock.js (shell only).
 *
 * Mirrors the left `<Sidebar />`: this component renders the visible
 * shell (icon rail + content host with the Files / Worktrees / Detail /
 * Context view children). Some inner content is still painted by legacy
 * JS through stable ids (ui.js writes `#detailBody` / `#detailTitle`),
 * so those ids stay plain divs here.
 *
 * The session context DAG is NOT here: it is a center perspective
 * (`components/chat/dag/dag-view.tsx`), reached from the chat pane's
 * top-right view toggle. Clicking a node in that graph is what
 * populates the Detail / Context views below.
 *
 * Open / view state lives in `useSessionStore.rightDock` and is
 * persisted to `localStorage` under the same keys the legacy
 * `right-dock.js` used (`rightSidebarOpen`, `rightSidebarView`) so a
 * stale tab from before the migration restores into the same state.
 */

import { memo, useEffect, useRef, useState } from "react";
import { BrowserResourceProjection } from "@/lib/browser/browser-resource-projection";
import { usePathname } from "next/navigation";
import { useSessionStore } from "@/lib/session-store";
import { useTranslation } from "@/lib/i18n";
import { useSimpleView } from "@/lib/interface-view/store";
import { ContextCommitTimeline } from "./context-commit-timeline";
import {
  sidebarNavIconClass,
  sidebarNavItemClass,
  sidebarNavLabelClass,
  sidebarToggleClass,
} from "../sidebar/nav-classes";
import { ActivePill } from "@/components/ui/active-pill";
import { Sidebar as SidebarShell } from "@/components/ui/sidebar";
// Animated nav icons (pqoqubbw/icons), shared with the left sidebar.
import {
  ActivityIcon,
  BoxIcon,
  CompassIcon,
  type AnimatedNavIconHandle,
  FolderOpenIcon,
  PanelLeftCloseIcon,
  PanelLeftOpenIcon,
} from "../animated-icons";
import { FileTree } from "../files/tree/file-tree";
import { shellPart } from "../shell-part";
import { PANEL_SNAP_WIDTHS } from "./running/agent-chart/panel-widths";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { resourceSessionId } from "@/lib/chat/resources/session-resources";
import { useCurrentProject } from "@/lib/files/files-shared";
import { projectFilesReadable, useMachines } from "@/lib/machines/store";
import { activateOnKey } from "@/lib/utils";
import { isMacPlatform } from "@/lib/shortcut-keys";
import { useResizableRail } from "../layout/use-resizable-rail";
import { profiled } from "@/lib/perf/profiled";
import {
  DetailPanel,
  SessionViewSwitch,
  VIEW_CONTEXT,
  VIEW_DETAIL,
} from "./detail-panel";

// View IDs that round-trip through the `data-view` attribute — e.g.
// "detail" picks `<div data-view="detail">`.
const VIEW_FILES = "files";
const VIEW_OVERVIEW = "overview";
const VIEW_RUNNING = "running";
const VIEW_RESOURCES = "resources";

// Mirrors the left sidebar's narrow-viewport overlay breakpoint (layout.css).
const NARROW_QUERY = "(max-width: 900px)";

function isNarrowViewport(): boolean {
  return typeof window !== "undefined" && window.matchMedia?.(NARROW_QUERY).matches === true;
}

/** The view a stored or requested name stands for; two are former names. */
function viewOf(stored: string): string {
  return stored === "pages" ? VIEW_RESOURCES : stored === "debugger" ? VIEW_RUNNING : stored;
}

const RunningPanel = shellPart(() => import("./running/running-panel").then((m) => m.RunningPanel));
const SessionOverviewPanel = shellPart(() => import("./overview/session-overview-panel").then((m) => m.SessionOverviewPanel));
const SessionResourcesPanel = shellPart(() => import("../session-resources/session-resources-panel").then((m) => m.SessionResourcesPanel));

/** The code of the view the panel opens on, so that it comes with the shell. */
export async function loadOpenView(): Promise<void> {
  const { open, view } = useSessionStore.getState().rightDock;
  if (!open) return;
  if (viewOf(view) === VIEW_OVERVIEW) await SessionOverviewPanel.load();
  if (viewOf(view) === VIEW_RUNNING) await RunningPanel.load();
  if (viewOf(view) === VIEW_RESOURCES) await SessionResourcesPanel.load();
}

// Memoized: the shell redraws on every tab and route change, and this takes no part in those.
export const RightSidebar = memo(function RightSidebar() {
  const { t, text } = useTranslation();
  const open = useSessionStore((s) => s.rightDock.open);
  const storedView = viewOf(useSessionStore((s) => s.rightDock.view));
  const nodeSelected = useSessionStore((s) => s.nodeSelected);
  const isNodeView = storedView === VIEW_DETAIL || storedView === VIEW_CONTEXT;
  // The simple view has no Activity; the stored view holds again in the full one.
  const simple = useSimpleView();
  const view = (isNodeView && !nodeSelected) || (simple && storedView === VIEW_RUNNING) ? VIEW_FILES : storedView;
  const setRightDockOpen = useSessionStore((s) => s.setRightDockOpen);
  const setRightDockView = useSessionStore((s) => s.setRightDockView);
  const pathname = usePathname();
  const onChatRoute = pathname === "/" || pathname === "/chat" || (pathname ?? "").startsWith("/s/");
  useEffect(() => {
    if (isNodeView && !nodeSelected) {
      setRightDockView(VIEW_FILES);
    }
  }, [isNodeView, nodeSelected, setRightDockView]);
  const [visible, setVisible] = useState(true);
  useEffect(() => {
    const update = () => setVisible(!document.hidden);
    update();
    document.addEventListener("visibilitychange", update);
    return () => document.removeEventListener("visibilitychange", update);
  }, []);
  const [activityResetSignal, setActivityResetSignal] = useState(0);
  const openRef = useRef(open);
  openRef.current = open;
  const isMac = isMacPlatform();

  // Auto-collapse when entering narrow viewport so the floating right drawer
  // does not cover the conversation column.
  useEffect(() => {
    const mq = window.matchMedia?.(NARROW_QUERY);
    if (!mq) return;
    const onChange = (event: MediaQueryListEvent) => {
      if (event.matches) setRightDockOpen(false);
    };
    mq.addEventListener("change", onChange);
    return () => mq.removeEventListener("change", onChange);
  }, [setRightDockOpen]);

  // Dismiss floating right drawer on outside pointer press or Escape.
  useEffect(() => {
    if (!open) return;
    const onPointerDown = (event: PointerEvent) => {
      if (!isNarrowViewport()) return;
      const target = event.target as Node | null;
      const el = document.getElementById("rightSidebar");
      if (!el || !target || el.contains(target)) return;
      if ((target as Element).closest?.("[data-radix-popper-content-wrapper], [role='menu'], [role='dialog']")) return;
      setRightDockOpen(false);
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (!isNarrowViewport() || event.key !== "Escape" || event.defaultPrevented) return;
      const target = event.target as Element | null;
      if (target?.closest?.("[role='dialog'], [role='menu'], input, textarea, [contenteditable='true']")) return;
      setRightDockOpen(false);
    };
    document.addEventListener("pointerdown", onPointerDown, true);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown, true);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [open, setRightDockOpen]);

  // Keyboard toggle parity with left sidebar: Cmd+Alt+B (macOS) / Ctrl+Alt+B.
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.shiftKey || !event.altKey) return;
      const mod = isMac ? (event.metaKey && !event.ctrlKey) : (event.ctrlKey && !event.metaKey);
      if (!mod || event.code !== "KeyB") return;
      event.preventDefault();
      setRightDockOpen(!openRef.current);
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [isMac, setRightDockOpen]);

  const {
    style: railStyle,
    shellProps: railShellProps,
    resizeHandleProps,
  } = useResizableRail({
    open,
    minWidth: 240,
    // A drag rests where one, two or three columns of an Agent's time chart
    // fit whole (288, 544, 800); the first is the default.
    maxWidth: PANEL_SNAP_WIDTHS[PANEL_SNAP_WIDTHS.length - 1],
    defaultWidth: PANEL_SNAP_WIDTHS[0],
    snapWidths: PANEL_SNAP_WIDTHS,
    direction: -1,
    railId: "right",
    active: onChatRoute,
    storageKey: "openprogram.right-sidebar-width",
    maxWindowShare: 0.55,
    onCollapse: () => setRightDockOpen(false),
  });
  // Animated nav icons (pqoqubbw/icons), driven from each row's / the
  // toggle button's hover.
  const toggleIconRef = useRef<AnimatedNavIconHandle>(null);
  const toggleOpenIconRef = useRef<AnimatedNavIconHandle>(null);
  const filesIconRef = useRef<AnimatedNavIconHandle>(null);
  const overviewIconRef = useRef<AnimatedNavIconHandle>(null);
  const runningIconRef = useRef<AnimatedNavIconHandle>(null);
  const resourcesIconRef = useRef<AnimatedNavIconHandle>(null);
  // Files 视图的树 scope：当前中央 tab 的项目（文件 tab 自带
  // projectId；会话/新标签页回落到会话绑定的项目）。
  // Pack active tab primitives into one string selector so split-divider resizes,
  // title edits, and unrelated tab updates never re-render the right sidebar.
  const activeTabSig = useCenterTabs((s) => {
    const tab = s.tabs.find((item) => item.id === s.activeId);
    const inGroup = s.groups.some((group) => Boolean(group.canvas) && group.visibleIds.includes(s.activeId ?? ""));
    return [
      tab?.kind ?? "",
      tab?.kind === "session" && tab.draft ? "1" : "",
      tab?.kind === "session" ? (tab.sessionId ?? "") : "",
      resourceSessionId(tab) ?? "",
      tab?.kind === "file" ? (tab.projectId ?? "") : "",
      inGroup ? "1" : "",
    ].join("\0");
  });
  const [activeTabKind, activeTabDraftFlag, activeTabSessionRaw, activeTabResRaw, activeTabFileProjRaw, inCanvasFlag] = activeTabSig.split("\0");
  const activeTabDraft = activeTabDraftFlag === "1";
  const activeTabSessionId = activeTabSessionRaw || null;
  const activeTabResourceSessionId = activeTabResRaw || null;
  const activeTabFileProjectId = activeTabFileProjRaw || null;
  const inCanvasGroup = inCanvasFlag === "1";
  const currentSessionId = useSessionStore((s) => s.currentSessionId);
  const [lastCanvasSessionId, setLastCanvasSessionId] = useState<string | null>(null);
  const canvasSessionId = useCenterTabs((s) => {
    const group = s.groups.find((item) => item.canvas && item.visibleIds.includes(s.activeId ?? ""));
    if (!group) return null;
    const active = s.tabs.find((tab) => tab.id === s.activeId);
    if (active?.kind === "session") return resourceSessionId(active);
    const sessions = s.tabs.filter((tab) => tab.kind === "session" && !tab.draft
      && group.visibleIds.includes(tab.id));
    return sessions.find((tab) => tab.sessionId === lastCanvasSessionId)?.sessionId
      ?? sessions.find((tab) => tab.sessionId === currentSessionId)?.sessionId
      ?? sessions[0]?.sessionId ?? null;
  });
  useEffect(() => {
    if (inCanvasGroup && activeTabKind === "session") {
      setLastCanvasSessionId(activeTabResourceSessionId);
    }
  }, [inCanvasGroup, activeTabKind, activeTabResourceSessionId]);
  // Tab metadata can briefly retain the previous session while /chat resets.
  // Never query or show that session unless the visible route and chat agree.
  const activitySessionId = inCanvasGroup ? canvasSessionId
    : activeTabKind === "session"
      ? !activeTabDraft && activeTabSessionId === currentSessionId
        && pathname === `/s/${encodeURIComponent(currentSessionId ?? "")}`
        ? activeTabSessionId : null
      : activeTabResourceSessionId;
  const currentProject = useCurrentProject(inCanvasGroup || activitySessionId
    ? { sessionId: activitySessionId, chatKey: activitySessionId }
    : undefined);
  // A New chat keeps its conversation id when its first message is sent,
  // and its project is resolved again as a conversation's. The tree keeps
  // the project it shows for that one conversation meanwhile: dropping it
  // for that moment reloads the tree and closes its folders. Another
  // conversation's project is never shown.
  const treeConversation = activeTabKind === "session" ? activeTabSessionId : null;
  const shownProject = useRef<{ conversation: string | null; projectId: string | null }>({ conversation: null, projectId: null });
  if (currentProject !== undefined) {
    shownProject.current = { conversation: treeConversation, projectId: currentProject?.id ?? null };
  }
  const heldProjectId = treeConversation && shownProject.current.conversation === treeConversation
    ? shownProject.current.projectId : null;
  const routedProjectId =
    activeTabKind === "file"
      ? activeTabFileProjectId
      : currentProject !== undefined ? (currentProject?.id ?? null) : heldProjectId;
  // Off the chat routes (Settings and other pages) the panel is hidden but
  // stays mounted, and the route no longer names a conversation, so the
  // project above falls back to the default one. The tree keeps the project
  // it last showed instead: switching it would load another project's tree
  // out of sight and load this one again on the way back.
  const onProjectChatRoute = pathname === "/chat" || (pathname ?? "").startsWith("/s/");
  const lastTreeProjectId = useRef<string | null>(null);
  if (onProjectChatRoute) lastTreeProjectId.current = routedProjectId;
  const treeProjectId = onProjectChatRoute ? routedProjectId : lastTreeProjectId.current;
  // A conversation just opened resolves its project for a moment, and the
  // tree of the one before is not shown meanwhile. It stays mounted, hidden
  // and idle: put away for that moment and brought back with the same
  // project, it was built again whole (every node of the tree, on every
  // switch whose route commits before the project resolves).
  const resolvingFrom = onProjectChatRoute && activeTabKind !== "file" && currentProject === undefined && !treeProjectId
    ? shownProject.current.projectId : null;
  const filesReadable = useMachines((s) =>
    !currentProject || currentProject.id !== treeProjectId || projectFilesReadable(currentProject, s.items),
  );
  // Once FileTree has mounted for a project, keep its `@pierre/trees` host
  // alive (hidden via non-inherited `content-visibility: hidden` and
  // `active={false}`) across temporary switches to NTP or projectless chats so
  // returning to a project never tears down and remounts `<file-tree-container>`.
  const visibleTreeProjectId = treeProjectId && !filesReadable ? null : (treeProjectId || resolvingFrom);
  const [keptTreeProjectId, setKeptTreeProjectId] = useState<string | null>(visibleTreeProjectId);
  if (visibleTreeProjectId && visibleTreeProjectId !== keptTreeProjectId) {
    setKeptTreeProjectId(visibleTreeProjectId);
  }
  const mountedTreeProjectId = visibleTreeProjectId ?? keptTreeProjectId;
  const treeHostHidden = !visibleTreeProjectId;

  function onToggleRail() {
    setRightDockOpen(!open);
  }
  function onNavClick(v: string) {
    // History / Execution Detail nav buttons only switch view +
    // ensure the panel is open. Collapsing is the top toggle's job.
    if (v === VIEW_RUNNING && view === VIEW_RUNNING) setActivityResetSignal(value => value + 1);
    setRightDockView(v);
    if (!open) setRightDockOpen(true);
  }

  // The `data-view` attr drives which child of `.right-view-host` shows
  // (`.right-sidebar[data-view="files"] .right-view[data-view="files"]
  // { display: flex }` in right-dock/view-host.css). `.collapsed` comes
  // and goes with `open`: the views, mounted in both states at the open
  // width, fade, and the toggle and the rows ride the card's moving left
  // edge (styles/base/layout.css, "Opening and closing").
  return (
    <SidebarShell
      id="rightSidebar"
      side="right"
      // The shadcn floating shell (components/ui/sidebar.tsx), parity
      // with the left `<Sidebar />`. `.sidebar` + `.right-sidebar` +
      // `.collapsed` classes are kept for the cascade rules in
      // right-dock/view-host.css (`.right-sidebar [data-view="..."]`
      // view switching) and the rail rules in styles/base/layout.css.
      className={
        "sidebar right-sidebar relative shrink-0 rail-shell " +
        (open ? "" : "collapsed")
      }
      style={railStyle}
      {...railShellProps}
      data-view={view}
    >
      <BrowserResourceProjection sessionId={activitySessionId} />
      {/* The resize handle draws nothing and stays mounted in both
          states; closed or closing, it takes no pointer
          (use-resizable-rail.ts). */}
      <div
        {...resizeHandleProps}
        aria-label={t("right.resize_panel")}
      />
      <div className="rail-content">
      {/* Header — the same 48px row as the left sidebar's, with the
          toggle at the LEFT edge, mirroring the left sidebar's toggle at
          its right edge: 8px in when open, centred in the collapsed card,
          riding the card's moving edge in between (.rail-header in
          styles/base/layout.css). */}
      <div className="rail-header">
        <button
          className={sidebarToggleClass}
          onClick={onToggleRail}
          onMouseEnter={() => (open ? toggleIconRef : toggleOpenIconRef).current?.startAnimation?.()}
          onMouseLeave={() => (open ? toggleIconRef : toggleOpenIconRef).current?.stopAnimation?.()}
          aria-label={open ? text("Hide panel", "隐藏面板") : text("Show panel", "显示面板")}
          data-tip={open ? text("Hide panel", "隐藏面板") : text("Show panel", "显示面板")}
          data-tip-keys={isMac ? "⌥ ⌘ B" : "Ctrl Alt B"}
          type="button"
        >
          {/* Mirror of the LEFT toggle — same components flipped on X,
              so the line weight is identical and the chevron points the
              opposite way. Open → ›, collapsed → ‹. Both stay mounted and
              cross-fade with the rail's move (.rail-toggle-glyphs). */}
          <span className="rail-toggle-glyphs" aria-hidden="true">
            <PanelLeftCloseIcon
              ref={toggleIconRef}
              size={20}
              className="rail-toggle-close"
              style={{ transform: "scaleX(-1)" }}
            />
            <PanelLeftOpenIcon
              ref={toggleOpenIconRef}
              size={20}
              className="rail-toggle-open"
              style={{ transform: "scaleX(-1)" }}
            />
          </span>
        </button>
      </div>

      <div className="flex flex-col gap-px shrink-0 px-[8px] pt-[8px]">
        {/* Detail / Context 不进图标轨：图标轨是并列的顶层入口，而这两个
            是 DAG 节点的从属面板。选中 DAG 节点时它们自己弹出，彼此之间
            靠 <SessionViewSwitch /> 切换。 */}
        <div
          className={
            sidebarNavItemClass +
            " right-nav-item rail-row relative" +
            (view === VIEW_FILES ? " right-nav-active text-nav-color-hover" : "")
          }
          data-view={VIEW_FILES}
          onClick={() => onNavClick(VIEW_FILES)}
          onMouseEnter={() => filesIconRef.current?.startAnimation?.()}
          onMouseLeave={() => filesIconRef.current?.stopAnimation?.()}
          role="button"
          tabIndex={0}
          onKeyDown={activateOnKey(() => onNavClick(VIEW_FILES))}
          aria-label={text("Project files", "项目文件")}
          data-rail-tip={text("Files", "文件")}
        >
          {view === VIEW_FILES ? <ActivePill layoutId="right-sidebar-nav-active" className="bg-bg-hover" /> : null}
          <span className={sidebarNavIconClass}>
            <FolderOpenIcon ref={filesIconRef} size={20} />
          </span>
          <span className={sidebarNavLabelClass}>{text("Files", "文件")}</span>
        </div>
        <div
          className={
            sidebarNavItemClass +
            " right-nav-item rail-row relative" +
            (view === VIEW_OVERVIEW ? " right-nav-active text-nav-color-hover" : "")
          }
          data-view={VIEW_OVERVIEW}
          onClick={() => onNavClick(VIEW_OVERVIEW)}
          onMouseEnter={() => overviewIconRef.current?.startAnimation?.()}
          onMouseLeave={() => overviewIconRef.current?.stopAnimation?.()}
          role="button"
          tabIndex={0}
          onKeyDown={activateOnKey(() => onNavClick(VIEW_OVERVIEW))}
          aria-label={text("Session overview", "对话概览")}
          data-rail-tip={text("Overview", "概览")}
        >
          {view === VIEW_OVERVIEW ? <ActivePill layoutId="right-sidebar-nav-active" className="bg-bg-hover" /> : null}
          <span className={sidebarNavIconClass}>
            <CompassIcon ref={overviewIconRef} size={20} />
          </span>
          <span className={sidebarNavLabelClass}>{text("Overview", "概览")}</span>
        </div>
        <div
          data-technical=""
          className={
            sidebarNavItemClass +
            " right-nav-item rail-row relative" +
            (view === VIEW_RUNNING ? " right-nav-active text-nav-color-hover" : "")
          }
          data-view={VIEW_RUNNING}
          onClick={() => onNavClick(VIEW_RUNNING)}
          onMouseEnter={() => runningIconRef.current?.startAnimation?.()}
          onMouseLeave={() => runningIconRef.current?.stopAnimation?.()}
          role="button"
          tabIndex={0}
          onKeyDown={activateOnKey(() => onNavClick(VIEW_RUNNING))}
          aria-label={text("Agents and programs in this conversation", "当前对话的 Agent 和程序")}
          data-rail-tip={text("Activity", "运行记录")}
        >
          {view === VIEW_RUNNING ? <ActivePill layoutId="right-sidebar-nav-active" className="bg-bg-hover" /> : null}
          <span className={sidebarNavIconClass}>
            <ActivityIcon ref={runningIconRef} size={20} />
          </span>
          <span className={sidebarNavLabelClass}>
            {text("Activity", "运行记录")}
          </span>
        </div>

        <div role="button" tabIndex={0}
          className={
            sidebarNavItemClass +
            " right-nav-item rail-row relative" +
            (view === VIEW_RESOURCES ? " right-nav-active text-nav-color-hover" : "")
          }
          data-view={VIEW_RESOURCES}
          data-resource-drop-session={activitySessionId || undefined}
          onClick={() => onNavClick(VIEW_RESOURCES)}
          onKeyDown={activateOnKey(() => onNavClick(VIEW_RESOURCES))}
          onMouseEnter={() => resourcesIconRef.current?.startAnimation?.()}
          onMouseLeave={() => resourcesIconRef.current?.stopAnimation?.()}
          aria-label={text("Session resources", "对话资源")}
          aria-expanded={open && view === VIEW_RESOURCES}
          aria-controls="sessionResourcesPanel"
          data-rail-tip={text("Resources", "资源")}>
          {view === VIEW_RESOURCES ? <ActivePill layoutId="right-sidebar-nav-active" className="bg-bg-hover" /> : null}
          <span className={sidebarNavIconClass}><BoxIcon ref={resourcesIconRef} size={20} /></span>
          <span className={sidebarNavLabelClass}>{text("Resources", "资源")}</span>
        </div>
      </div>

      {/* Mounted in both states at the open width, against the card's
          right edge, which stays put; collapsed, faded out, and inert
          once the close has settled (use-resizable-rail.ts).
          What polls or streams in the views runs only while the panel is
          open (`active`). */}
      <div className="right-view-host rail-open-only rail-open-width">
        {/* Files view — the default: a plain project file tree. */}
        <div className="right-view" data-view={VIEW_FILES} style={resolvingFrom ? { contentVisibility: "hidden" } : undefined}>
          {treeProjectId && !filesReadable ? (
            <div
              style={{ padding: 16, fontSize: "var(--right-panel-meta-size, var(--fs-sm))", color: "var(--text-secondary)" }}
            >
              {text("This project's files live on its remote machine.", "该项目的文件夹位于远程机器上。")}
            </div>
          ) : !treeProjectId && !resolvingFrom ? (
            <div
              style={{ padding: 16, fontSize: "var(--right-panel-meta-size, var(--fs-sm))", color: "var(--text-secondary)" }}
            >
              {text("Bind a project to browse files", "绑定项目后可浏览文件")}
            </div>
          ) : null}
          {mountedTreeProjectId ? (
            <div className="right-file-tree-host" data-hidden={treeHostHidden ? "" : undefined} aria-hidden={treeHostHidden ? true : undefined}>
              {profiled("FileTree", <FileTree projectId={mountedTreeProjectId} active={!!treeProjectId && filesReadable && open && visible && view === VIEW_FILES} />)}
            </div>
          ) : null}
        </div>
        {/* Session Overview view — derived Outputs, Subagents, Sources. */}
        <div className="right-view" data-view={VIEW_OVERVIEW}>
          <SessionOverviewPanel sessionId={activitySessionId} active={open && visible && view === VIEW_OVERVIEW} />
        </div>
        {/* One conversation-owned view for Agents and their managed programs. */}
        <div className="right-view" data-view={VIEW_RUNNING}>
          <RunningPanel sessionId={activitySessionId} active={open && visible && view === VIEW_RUNNING} resetSignal={activityResetSignal} />
        </div>
        <div id="sessionResourcesPanel" className="right-view" data-view={VIEW_RESOURCES} data-resource-drop-session={open && view === VIEW_RESOURCES ? activitySessionId || undefined : undefined}>
          <SessionResourcesPanel sessionId={activitySessionId} active={open && visible && view === VIEW_RESOURCES} />
        </div>
        {/* Detail view: ui.js showDetail() writes innerHTML into
            #detailBody and textContent into #detailTitle. The template
            here pre-renders the empty-state markup that the legacy
            HTML used; the AppShell's /chat-route reset re-applies it. */}
        <div id="detailPanel" className="right-view" data-view={VIEW_DETAIL}>
          <SessionViewSwitch current={VIEW_DETAIL} />
          <DetailPanel />
        </div>
        <div id="commitsPanel" className="right-view" data-view={VIEW_CONTEXT}>
          <SessionViewSwitch current={VIEW_CONTEXT} />
          <ContextCommitTimeline />
        </div>
      </div>
      </div>
    </SidebarShell>
  );
});
