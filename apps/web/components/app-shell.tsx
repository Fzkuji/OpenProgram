"use client";

import { memo, useEffect, useLayoutEffect, useMemo, useRef, useState, type CSSProperties } from "react";
import { createPortal } from "react-dom";
import dynamic from "next/dynamic";
import { AfterStartup, AppNotices, FileTabPane, PENDING_PANE, ReviewTabPane, RunTabPane, useAppCore } from "./app-core";
import { isChatRoute } from "@/lib/tabs/navigation/chat-shown";
import { PageShell } from "./page-shell";
import { Sidebar } from "./sidebar/sidebar";
import { RightSidebar, loadOpenView } from "./right-sidebar/right-sidebar";
import { shellPart } from "./shell-part";
import { usePhoneViewport } from "@/lib/layout/phone";
import { useHoldsOwnConversation } from "./applications/application-conversation";
import { ControlTips } from "./control-tips";
import { CenterTabStrip } from "./center-tabs/strip/center-tab-strip";
import { CanvasControls } from "./center-tabs/canvas/canvas-controls";
import { playCanvasTransition } from "@/lib/tabs/canvas/canvas-transition";
import { resolveFullscreenTarget } from "@/lib/tabs/canvas/canvas-fullscreen";
import { canvasCssGeometry, leaves, rowLayout } from "@/lib/tabs/canvas/canvas-layout";
import { smallCanvasPanes, useCenterBodySize, watchCenterBodySize } from "@/lib/tabs/canvas/center-body-size";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { topLevelTabs } from "@/lib/browser/web-tab/web-page-management";
import {
  findCenterTabGroup,
  resolveCenterTabPanes,
} from "@/lib/tabs/center-tab-groups";
import {
  desktopBridge,
  installDesktopMenuHandlers,
  setDesktopSplitLayoutAvailable,
} from "@/lib/desktop/desktop-bridge";
import { CommandPalette } from "./command-palette/command-palette-shell";
import { ZoomIndicator } from "./ui/zoom-indicator";
import { Composer } from "./chat/composer";
import { WelcomeScreen } from "./chat/welcome/welcome-screen";
import { MessageList } from "./chat/messages/list/message-list";
import { DagView } from "./chat/dag/dag-view";
import { ViewControls } from "./chat/pane/view-controls";
import { useSessionStore } from "@/lib/session-store";
import { useWebTabPip } from "@/lib/browser/web-tab/web-tab-pip-store";
import { useCanvasOverview } from "@/lib/tabs/canvas/canvas-overview";
import { SessionScopeProvider } from "@/lib/session-store/session-scope";
import { useTranslation } from "@/lib/i18n";
import { isSplitLayoutAvailable } from "@/lib/tabs/canvas/split-layout";
import { newSession } from "@/lib/runtime-bridge/session/conversations";
import { enterExclusiveCoverageMode } from "@/lib/runtime-bridge/dag";
import { hostPaintsRows } from "@/lib/chat/history/message-window";
import { profiled } from "@/lib/perf/profiled";

const BuiltinTabPane = shellPart(() => import("./center-tabs/pages/builtin-tab-pane").then((m) => m.BuiltinTabPane), PENDING_PANE);
const BrowserHomePage = shellPart(() => import("./center-tabs/browser/browser-home-page").then((m) => m.BrowserHomePage), PENDING_PANE);
const WindowTabPane = shellPart(() => import("./center-tabs/window/window-tab-pane").then((m) => m.WindowTabPane), PENDING_PANE);
const AgentTerminalTab = shellPart(() => import("./center-tabs/pages/agent-terminal-tab").then((m) => m.AgentTerminalTab), PENDING_PANE);
const ApplicationTabPane = shellPart(() => import("./center-tabs/pages/application-tab-pane").then((m) => m.ApplicationTabPane), PENDING_PANE);
const CenterFilePanes = shellPart(() => import("./center-tabs/files/persistent-file-panes").then((m) => m.CenterFilePanes));
const FilesPage = shellPart(() => import("./center-tabs/files/files-page").then((m) => m.FilesPage), PENDING_PANE);
const NewTabPage = shellPart(() => import("./center-tabs/pages/new-tab-page").then((m) => m.NewTabPage), PENDING_PANE);
const TerminalPage = shellPart(() => import("./center-tabs/pages/terminal-page").then((m) => m.TerminalPage), PENDING_PANE);
const WebTabPane = shellPart(() => import("./center-tabs/browser/web-tab-pane").then((m) => m.WebTabPane), PENDING_PANE);

// Heavy overlay / secondary surfaces load in separate chunks so first shell
// paint stays focused on core chat & navigation.
const CodeRainArrivals = dynamic(
  () => import("./chat/welcome/code-rain-arrivals").then((m) => m.CodeRainArrivals),
  { ssr: false },
);
const PhoneShell = dynamic(() => import("./layout/phone-shell").then((m) => m.PhoneShell), { ssr: false });
const CanvasOverview = dynamic(
  () => import("./center-tabs/canvas/canvas-overview").then((m) => m.CanvasOverview),
  { ssr: false },
);
const WebTabPip = dynamic(() => import("./center-tabs/pip/web-tab-pip").then((m) => m.WebTabPip), { ssr: false });
const AppPreviewPip = dynamic(
  () => import("./center-tabs/pip/app-preview-pip").then((m) => m.AppPreviewPip),
  { ssr: false },
);
// Opened by a click: read ahead with the panes.
const PeerSessionPane = shellPart(() => import("./chat/pane/peer-session-pane").then((m) => m.PeerSessionPane));
// First-run desktop permission onboarding loads only inside the Electron app.
const FirstRunPermissions = dynamic(
  () => import("./settings/devices/first-run-permissions").then((m) => m.FirstRunPermissions),
  { ssr: false },
);

const LONE_PANE = { left: "0px", top: "0px", width: "100%", height: "100%" };
/** Hidden keep-alive style for the singleton chat pane (non-inherited `contentVisibility`). */
const HIDDEN_CHAT_PANE: CSSProperties = { position: "absolute", ...LONE_PANE, display: "flex", flexDirection: "column", contentVisibility: "hidden", zIndex: -1 };

// Scripts shared by every page — loaded once on shell mount and kept alive for
// the whole session. Page-specific scripts live in PageShell. Files sit in
// apps/web/public/js/shared/ so the static tree groups them together.
// Legacy shared JS modules. We keep loading the ones that the
// not-yet-migrated chat page + sidebar + right rail still depend on;
// the settings/functions/chats trios are gone (migrated to React).
// `shared/conversations.js` is migrated — see `apps/web/lib/conversations.ts`
// (imported for side effects by `useWS`).
// All legacy public/js scripts are migrated to lib/ — see the
// `import "@/lib/..."` side-effect imports above.
// Markdown and KaTeX are bundled npm dependencies. There is no runtime
// script injection or external-library readiness gate.

// Routes where the right sidebar (History / Execution Detail) is
// relevant. Functions / Chats / Settings don't need it, so it's hidden
// there even though the DOM persists.
/**
 * The single-session composer, scoped to whichever chat is focused.
 *
 * Split panes each declare their own scope (`PeerSessionPane`); this is the
 * non-split counterpart, and its existence is what lets the Composer drop
 * every "no scope → read the focused global slice" fallback. `__new__` stands
 * in before any chat exists — the same placeholder key the draft maps use.
 * Memoized: a shell redraw (a tab or route change) is not a composer change.
 */
const FocusedComposer = memo(function FocusedComposer() {
  const sid = useSessionStore(
    (s) => s.activeChatKey ?? s.currentSessionId ?? "__new__",
  );
  return (
    <SessionScopeProvider sid={sid}>
      <Composer />
    </SessionScopeProvider>
  );
});

/** The shell with the parts its first screen shows, for app/(shell)/layout.tsx. */
export async function loadAppShell() {
  await loadOpenView();
  return AppShell;
}

export function AppShell({ children }: { children: React.ReactNode }) {
  const pathname = useAppCore();

  // Debug hooks for the desktop multi-window acceptance runs, which drive
  // the renderer over CDP and therefore can only reach the stores through
  // `window`. Not read by any application code.
  useEffect(() => {
    window.__centerTabs = useCenterTabs;
    import("@/lib/desktop/desktop-bridge").then((m) => {
      window.__desktopTransfer = {
        desktopBridge: m.desktopBridge,
        buildTransferPayload: m.buildTransferPayload,
        stageIncomingTransfer: m.stageIncomingTransfer,
        placementForDropIntent: m.placementForDropIntent,
        acceptedTransfers: m.acceptedTransfers,
      };
    });
    return () => {
      delete window.__centerTabs;
      delete window.__desktopTransfer;
    };
  }, []);

  // Mount targets for chat-page React portals rendered directly by PageShell.
  const phoneViewport = usePhoneViewport();
  const hasWebTabPip = useWebTabPip((s) => Boolean(s.tabId || s.backgroundTabId));
  const hasCanvasOverview = useCanvasOverview((s) => s.mode !== null);
  const [composerMount, setComposerMount] = useState<HTMLElement | null>(null);
  const [welcomeMount, setWelcomeMount] = useState<HTMLElement | null>(null);
  const [messagesMount, setMessagesMount] = useState<HTMLElement | null>(null);
  useLayoutEffect(() => {
    setComposerMount(document.getElementById("composer-mount"));
    setWelcomeMount(document.getElementById("welcome-mount"));
    setMessagesMount(document.getElementById("messages-mount"));
  }, []);

  // Desktop shell (Electron): read `desktopBridge()` synchronously on Frame 0
  // so Electron never mounts browser-layout CenterTabStrip and snaps to
  // desktop-tab-row after hydration. Inline <head> script also sets the
  // html classes pre-paint; useEffect finishes menu handler registration.
  const [isDesktop] = useState(() => Boolean(desktopBridge()));
  useEffect(() => {
    const bridge = desktopBridge();
    if (bridge) {
      document.documentElement.classList.add("is-desktop");
      if (bridge.platform === "win32") {
        document.documentElement.classList.add("desktop-windows");
      }
      installDesktopMenuHandlers();
    }
  }, []);

  // Center tab container — which pane the center column shows. The
  // chat surface is a SINGLETON: session tabs merely reveal it (it
  // stays mounted, display:none, under file / new-tab panes).
  const tabs = useCenterTabs((s) => s.tabs);
  const groups = useCenterTabs((s) => s.groups);
  const activeId = useCenterTabs((s) => s.activeId);
  const activeTab = tabs.find((tab) => tab.id === activeId);
  // An application window that is a conversation (Auto Research) has no right sidebar.
  const applicationHoldsChat = useHoldsOwnConversation(
    activeTab?.kind === "application" ? activeTab.applicationInstanceId : null);
  const activeKind = activeTab?.kind ?? "session";
  // Session tabs carry their own perspective (transcript / context DAG).
  const activeTabDagView = activeKind === "session" && !!activeTab?.dagView;
  const activeGroup = activeId
    ? findCenterTabGroup(groups, activeId)
    : undefined;
  const splitRatio = useCenterTabs((s) => s.splitRatio);
  const centerBodyRef = useRef<HTMLDivElement | null>(null);
  // The body's size, from its ResizeObserver's entries: no layout read in
  // the frames of a rail's move (lib/tabs/canvas/center-body-size.ts).
  useEffect(() => {
    const node = centerBodyRef.current;
    return node ? watchCenterBodySize(node) : undefined;
  }, []);
  const splitAvailable = useCenterBodySize((size) => isSplitLayoutAvailable(size.width));
  const compoundPanes = resolveCenterTabPanes(activeGroup, tabs, activeId);
  const focusedPanes = resolveCenterTabPanes(
    undefined,
    tabs,
    activeGroup?.focusedId ?? activeId,
  );
  // Split is a DOM layout concern, so it works in the browser too — web
  // tabs there are iframes, which pane like any other element. The only
  // desktop-specific part is the native web view, whose bounds already
  // follow the pane rect (WebTabPane → registerVisibleWebTabBounds).
  // Below the two panes' combined minimum width there is no room to split,
  // so fall back to the focused tab alone.
  const panes = topLevelTabs(tabs, groups).length === 0
    ? []
    : activeGroup ? compoundPanes : focusedPanes;
  const canvas = useMemo(() => activeGroup?.canvas ?? rowLayout(activeId ? [activeId] : [], splitRatio), [activeGroup?.canvas, activeId, splitRatio]);
  const canvasLeaves = leaves(canvas.root);
  const smallPanes = new Set(useCenterBodySize((size) => smallCanvasPanes(canvas.root, size.width, size.height)).split(" "));
  // Panes sit in the canvas as shares of it (calc(% + px)), so the browser
  // sizes them in the same layout pass as the canvas; the measured size
  // above only decides whether a pane is too small to show.
  const canvasInset = canvasLeaves.length > 1 ? 1 : 0;
  const cssGeometry = useMemo(() => canvasCssGeometry(canvas.root, canvasInset), [canvas.root, canvasInset]);
  const webIds = panes.flatMap(p => p.kind !== "session" && tabs.find(t => t.id === p.tabId)?.kind === "web" ? [p.tabId] : []);
  const liveWebIds = new Set([...(activeId && webIds.includes(activeId) ? [activeId] : []), ...webIds.filter(id => id !== activeId)].slice(0, 8));
  const sessionPaneIndex = panes.findIndex((pane) => pane.kind === "session");
  const activePeerIndex =
    sessionPaneIndex < 0 && activeTabDagView && activeId
      ? panes.findIndex((pane) => pane.kind === "peer" && pane.tabId === activeId)
      : -1;
  const fullscreenTarget = resolveFullscreenTarget(panes, activeId, activeTabDagView);
  const showChat = isChatRoute(pathname);
  const paintRows = hostPaintsRows(showChat, sessionPaneIndex, activeTabDagView);
  const hasFileTab = tabs.some((tab) => tab.kind === "file");
  const [mountFilePanes, setMountFilePanes] = useState(hasFileTab);
  if (hasFileTab && !mountFilePanes) setMountFilePanes(true);
  // Paint-gate treats ancestor `display:none` (split / non-chat route) as
  // hidden. DagView only flushes on `visible`, which stays true across
  // those. Flush here when the host is actually on screen.
  useEffect(() => {
    if (showChat && (sessionPaneIndex >= 0 || activePeerIndex >= 0) && activeTabDagView) {
      enterExclusiveCoverageMode();
    }
  }, [showChat, sessionPaneIndex, activePeerIndex, activeTabDagView]);
  useEffect(() => {
    setDesktopSplitLayoutAvailable(
      isDesktop && activeKind === "session" && splitAvailable,
    );
  }, [isDesktop, activeKind, splitAvailable]);

  // A layout change the canvas buttons announced (red, yellow, green, the
  // tiling menu) animates from here, before its first frame paints.
  useLayoutEffect(() => {
    playCanvasTransition();
  }, [canvas, activeId, panes, showChat, activeTabDagView]);

  function centerPaneClassName(_index: number) { return "center-canvas-content"; }
  function centerPaneStyle(index: number): CSSProperties {
    const item = panes[index];
    const tabId = item?.kind === "session" ? item.activeTabId : item?.tabId;
    const p = canvasLeaves.find(p => p.content === tabId);
    if (!p) return { display: "none" };
    const zoomed = canvas.zoomedPaneId === p.id;
    const hidden = (canvas.zoomedPaneId && !zoomed) || smallPanes.has(zoomed ? "viewport" : p.id);
    // No per-pane title bar: content fills its pane. In a multi-pane layout
    // every pane is its own floating card (see `.center-col[data-split]` in
    // styles/base/layout.css), so it keeps a 1px inset and the cards' 16px corners; a lone
    // pane is flush inside the centre card, whose rounded clip then holds
    // its content. A web tab's native view escapes that clip, so its page
    // meets the card edge with square corners, as a browser window does.
    const css = !canvasInset ? LONE_PANE : zoomed ? cssGeometry.viewport : cssGeometry.panes.get(p.id)!;
    return { position:"absolute",...css,minWidth:0,minHeight:0,overflow:"hidden",borderRadius:canvasInset ? 16 : undefined,display:hidden?"none":"flex",flexDirection:"column" };
  }

  const fileLayoutEntries = panes.flatMap((pane, index) =>
    pane.kind !== "session" && tabs.find((tab) => tab.id === pane.tabId)?.kind === "file"
      ? [[pane.tabId, { className: centerPaneClassName(index), style: centerPaneStyle(index) }] as const]
      : [],
  );
  const activeFileIdsKey = fileLayoutEntries.map(([id]) => id).join("\0");
  const fileLayoutsJson = fileLayoutEntries.length ? JSON.stringify(fileLayoutEntries) : "";
  const chatHidden = sessionPaneIndex < 0 && activePeerIndex < 0;

  function renderTabPane(tabId: string, kind: "peer" | "tab") {
    const tab = tabs.find((candidate) => candidate.id === tabId);
    if (!tab) return null;
    if (kind === "peer") {
      return (
        <PeerSessionPane
          tabId={tab.id}
          sessionId={tab.sessionId ?? null}
          title={tab.title}
          showTitle={false}
        />
      );
    }
    if (tab.kind === "file" && tab.path && (tab.projectId || (tab.readOnly && tab.fileSessionId))) {
      return <FileTabPane projectId={tab.projectId || ""} path={tab.path} sessionId={tab.fileSessionId} readOnly={tab.readOnly} previewSessionId={tab.previewOwnerSessionId} line={tab.scrollToLine} lineSequence={tab.scrollSequence} />;
    }
    if (tab.kind === "web") {
      return <WebTabPane tabId={tab.id} url={tab.url ?? ""} suspended={!liveWebIds.has(tab.id)} />;
    }
    if (tab.kind === "application" && tab.applicationInstanceId) {
      return <ApplicationTabPane instanceId={tab.applicationInstanceId} />;
    }
    if (tab.kind === "window") return <WindowTabPane tabId={tab.id} windowId={tab.nativeWindowId} app={tab.nativeWindowApp} />;
    if (tab.kind === "run") return <RunTabPane sessionId={tab.runSessionId ?? ""} rootNodeId={tab.runRootNodeId} />;
    if (tab.kind === "ntp") return <NewTabPage />;
    if (tab.kind === "builtin" && tab.page) {
      if (tab.page === "review") {
        return (
          <ReviewTabPane
            sessionId={tab.reviewSessionId ?? ""}
            assistantMsgId={tab.reviewMsgId}
            initialScope={tab.reviewScope}
            initialPath={tab.reviewPath}
            initialFolder={tab.reviewFolder}
            opened={tab.reviewOpened}
          />
        );
      }
      if (tab.page === "browser") return <BrowserHomePage />;
      if (tab.page === "files") return <FilesPage />;
      if (tab.page === "terminal" && tab.terminalId) {
        return <AgentTerminalTab tabId={tab.id} terminalId={tab.terminalId} sessionId={tab.terminalSessionId} />;
      }
      if (tab.page === "terminal") return <TerminalPage key={tab.id} preset="shell" tab={tab.terminalTab} shell={tab.terminalShell} />;
      if (tab.page === "claude") return <TerminalPage preset="claude" />;
      return <BuiltinTabPane page={tab.page} />;
    }
    return null;
  }

  return (
    <div
      className={isDesktop ? "desktop-frame" : undefined}
      style={
        isDesktop
          ? { display: "flex", flexDirection: "column", height: "100vh" }
          : undefined
      }
    >
      {/* Desktop (Electron): the tab strip is window chrome — one full-width
         row with macOS traffic lights or Windows caption controls embedded
         at the platform-native end. Always visible on every route. The strip
         is a singleton; when it lives here it must NOT also render inside
         center-col below. */}
      {isDesktop ? (
        <div className="desktop-tab-row">
          <span className="desktop-resize-edge desktop-resize-n" aria-hidden="true" />
          <span className="desktop-resize-edge desktop-resize-w" aria-hidden="true" />
          <span className="desktop-resize-edge desktop-resize-e" aria-hidden="true" />
          {profiled("CenterTabStrip", <CenterTabStrip />)}
        </div>
      ) : null}
      <div
        className="app"
        data-split={canvasLeaves.length > 1 && !canvas.zoomedPaneId ? "" : undefined}
      >
      {profiled("Sidebar", <Sidebar />)}
      <ControlTips />
      {/* Center column: browser-style tab strip over the active tab's
         pane. `order: 2` slots it where `.app .main` used to sit (the
         chat .main is now a grandchild, flexing inside .center-body).
         Hidden (not unmounted) on non-chat routes. */}
      <div
        className="center-col"
        data-split={canvasLeaves.length > 1 && !canvas.zoomedPaneId ? "" : undefined}
        data-right-rail-hidden={applicationHoldsChat ? "" : undefined}
        data-canvas-overview-open={hasCanvasOverview ? "" : undefined}
        style={{
          display: showChat ? "flex" : "none",
          flexDirection: "column",
          flex: "1 1 auto",
          minWidth: 0,
          order: 2,
        }}
      >
        {!isDesktop ? profiled("CenterTabStrip", <CenterTabStrip />) : null}
        <div
          ref={centerBodyRef}
          className="center-body"
          data-canvas-root="true"
          style={{ flex: 1, minHeight: 0, display: "flex", position: "relative" }}
        >
          {/* Chat shell is mounted ONCE at the layout level and kept
             alive across session switches AND non-session tabs. This
             is what makes the WS + DOM + right sidebar state persist.
             The context-DAG perspective is a SIBLING of that shell,
             also always mounted: the DAG renderer paints into its host
             DOM on every capture, so unmounting it would blank the
             graph until the next one. `data-center-view` swaps which of
             the two is visible (see .center-pane-chat in chat.css) —
             a display flip, so the perspective toggle is instant. */}
          <div
            className={
              (sessionPaneIndex < 0
                ? "center-single-pane"
                : centerPaneClassName(sessionPaneIndex)) + " center-pane-chat"
            }
            data-center-tab-id={
              panes[sessionPaneIndex]?.kind === "session"
                ? panes[sessionPaneIndex].activeTabId
                : activePeerIndex >= 0 ? (activeId ?? undefined) : undefined
            }
            data-fullscreen-target={fullscreenTarget?.host === "chat" ? "true" : undefined}
            data-center-view={activeTabDagView ? "dag" : "session"}
            aria-hidden={chatHidden ? true : undefined}
            style={
              sessionPaneIndex >= 0
                ? centerPaneStyle(sessionPaneIndex)
                : activePeerIndex >= 0
                  ? { ...centerPaneStyle(activePeerIndex), zIndex: 4 }
                  : HIDDEN_CHAT_PANE
            }
          >
            <PageShell page="chat" />
            <DagView visible={activeTabDagView} />
            <ViewControls />
          </div>
          {showChat && activeId && panes.length > 0 ? <CanvasControls layout={canvas} targetId={activeId} /> : null}
          {showChat
            ? panes.map((pane, index) => {
                if (pane.kind === "session") return null;
                const paneTab = tabs.find((tab) => tab.id === pane.tabId);
                if (paneTab?.kind === "file") return null;
                const content = renderTabPane(pane.tabId, pane.kind);
                if (!content) return null;
                return (
                  <div
                    key={pane.key}
                    data-center-tab-id={pane.tabId}
                    data-fullscreen-target={
                      fullscreenTarget?.host === "peer" && fullscreenTarget.tabId === pane.tabId
                        ? "true"
                        : undefined
                    }
                    data-page-surface={pane.kind === "peer" ? undefined : ""}
                    onPointerDownCapture={() => useCenterTabs.getState().setActive(pane.tabId)}
                    className={centerPaneClassName(index)}
                    style={centerPaneStyle(index)}
                  >
                    {content}
                  </div>
                );
              })
            : null}
          {mountFilePanes ? (
            <CenterFilePanes tabs={tabs} activeFileIdsKey={activeFileIdsKey} fileLayoutsJson={fileLayoutsJson} />
          ) : null}
          {showChat ? <AfterStartup now={hasWebTabPip}><WebTabPip /></AfterStartup> : null}
          {showChat ? <AfterStartup><AppPreviewPip /></AfterStartup> : null}
          {showChat && tabs.length === 0 ? <EmptyCenter /> : null}
          {showChat ? <AfterStartup now={hasCanvasOverview}><CanvasOverview /></AfterStartup> : null}
        </div>
      </div>
      {/* Non-chat routes render their own page content via the router,
         inside the same centre card the chat column uses. */}
      {!showChat && (
        <div
          className="center-col page-col"
          style={{ display: "flex", flex: "1 1 auto", minWidth: 0, order: 2 }}
        >
          {children}
        </div>
      )}
      {/* Right sidebar — persistent across conversations. Hidden (not
         unmounted) on non-chat routes so its state survives. */}
      <div style={{ display: showChat && !applicationHoldsChat ? "contents" : "none" }}>
        {profiled("RightSidebar", <RightSidebar />)}
      </div>
      {/* Phone only: the drawer's scrim, edge swipe and keyboard-aware height. */}
      <AfterStartup now={phoneViewport}><PhoneShell /></AfterStartup>
      {composerMount && createPortal(profiled("Composer", <FocusedComposer />), composerMount)}
      {welcomeMount && createPortal(<WelcomeScreen />, welcomeMount)}
      {messagesMount && createPortal(profiled("MessageList", <MessageList paintRows={paintRows} />), messagesMount)}
      {messagesMount ? <AfterStartup><CodeRainArrivals mount={messagesMount} /></AfterStartup> : null}
      {isDesktop ? <ZoomIndicator /> : null}
      {isDesktop ? <AfterStartup><FirstRunPermissions /></AfterStartup> : null}
      <AppNotices />
      <CommandPalette />
      </div>
    </div>
  );
}

/** Shown when every center tab is closed, so the column is never blank. */
function EmptyCenter() {
  const { text } = useTranslation();
  return (
    <div className="center-empty">
      <p>{text("No open tabs", "没有打开的标签页")}</p>
      <button
        type="button"
        className="center-empty-btn"
        onClick={() => newSession(useCenterTabs.getState().openDraftSessionTab())}
      >
        {text("New chat", "新建对话")}
      </button>
    </div>
  );
}
