"use client";

import { memo, useEffect, useLayoutEffect, useMemo, useRef, useState, type CSSProperties } from "react";
import { createPortal } from "react-dom";
import dynamic from "next/dynamic";
import { usePathname } from "next/navigation";
import { useAppRouter } from "@/lib/nav/use-app-router";
import { BuiltinAgentLanguage } from "@/lib/agents/agents-query";
import { PageShell } from "./page-shell";
import { Sidebar } from "./sidebar/sidebar";
import { RightSidebar } from "./right-sidebar/right-sidebar";
import { usePhoneViewport, useTouchPhone } from "@/lib/layout/phone";
import { useHoldsOwnConversation } from "./applications/application-conversation";
import { ControlTips } from "./control-tips";
import { CenterTabStrip } from "./center-tabs/strip/center-tab-strip";
import { CanvasControls } from "./center-tabs/canvas/canvas-controls";
import { playCanvasTransition } from "@/lib/tabs/canvas/canvas-transition";
import { sessionForShellReturn } from "@/lib/tabs/navigation/shell-session";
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
import { ToastHost } from "./ui/toast-host";
import { ZoomIndicator } from "./ui/zoom-indicator";
import { ConnectionBanner } from "./ui/connection-banner";
import { Composer } from "./chat/composer";
import { LegacyTopbarBridge } from "./chat/top-bar";
import { WelcomeScreen } from "./chat/welcome/welcome-screen";
import { MessageList } from "./chat/messages/list/message-list";
import { DagView } from "./chat/dag/dag-view";
import { ViewControls } from "./chat/pane/view-controls";
import { useSessionStore } from "@/lib/session-store";
import { useRewindStore } from "@/lib/chat/rewind/rewind-store";
import { useWebTabPip } from "@/lib/browser/web-tab/web-tab-pip-store";
import { useCanvasOverview } from "@/lib/tabs/canvas/canvas-overview";
import { SessionScopeProvider } from "@/lib/session-store/session-scope";
import { useTranslation } from "@/lib/i18n";
import { isSplitLayoutAvailable } from "@/lib/tabs/canvas/split-layout";
import { getSocket, runtimeState } from "@/lib/runtime-bridge/state";
import { newSession } from "@/lib/runtime-bridge/session/conversations";
import { markSessionReadLocally, windowVisibilityChanged } from "@/lib/runtime-bridge/session/chat-handlers";
import { completeTabRouteNavigation } from "@/lib/tabs/navigation/route";
import { setNavigate } from "@/lib/nav/navigate";
import { startAttentionBridge } from "@/lib/desktop/attention";
import { openSession, reopenActiveSessionRoute } from "@/lib/tabs/navigation/open-session";
import { enterExclusiveCoverageMode, renderHistoryGraph } from "@/lib/runtime-bridge/dag";
import { initOverlayScrollbars } from "@/lib/runtime-bridge/dom/scrollbar";
import { hostPaintsRows } from "@/lib/chat/history/message-window";
import { profiled } from "@/lib/perf/profiled";
import { onStartupReady } from "@/lib/net/startup-ready";

/** A tab pane whose chunk is still on its way: the empty pane, no text.
 *  `preloadDeferredPanes` fetches every pane chunk once the shell has
 *  painted, so this is normally seen only for a tab restored at start. */
function DeferredPaneLoading() {
  return <div className="h-full" data-pane-pending="" />;
}

const BuiltinTabPane = dynamic(
  () => import("./center-tabs/pages/builtin-tab-pane").then((module) => module.BuiltinTabPane),
  { ssr: false, loading: DeferredPaneLoading },
);
const BrowserHomePage = dynamic(
  () => import("./center-tabs/browser/browser-home-page").then((module) => module.BrowserHomePage),
  { ssr: false, loading: DeferredPaneLoading },
);
const WindowTabPane = dynamic(
  () => import("./center-tabs/window/window-tab-pane").then((module) => module.WindowTabPane),
  { ssr: false, loading: DeferredPaneLoading },
);
const AgentTerminalTab = dynamic(
  () => import("./center-tabs/pages/agent-terminal-tab").then((module) => module.AgentTerminalTab),
  { ssr: false, loading: DeferredPaneLoading },
);
const ApplicationTabPane = dynamic(
  () => import("./center-tabs/pages/application-tab-pane").then((module) => module.ApplicationTabPane),
  { ssr: false, loading: DeferredPaneLoading },
);
const FileTabPane = dynamic(
  () => import("./center-tabs/files/file-tab-pane").then((module) => module.FileTabPane),
  { ssr: false, loading: DeferredPaneLoading },
);
const ReviewTabPane = dynamic(
  () => import("./center-tabs/review/review-tab-pane").then((module) => module.ReviewTabPane),
  { ssr: false, loading: DeferredPaneLoading },
);
const FilesPage = dynamic(
  () => import("./center-tabs/files/files-page").then((module) => module.FilesPage),
  { ssr: false, loading: DeferredPaneLoading },
);
const NewTabPage = dynamic(
  () => import("./center-tabs/pages/new-tab-page").then((module) => module.NewTabPage),
  { ssr: false, loading: DeferredPaneLoading },
);
const TerminalPage = dynamic(
  () => import("./center-tabs/pages/terminal-page").then((module) => module.TerminalPage),
  { ssr: false, loading: DeferredPaneLoading },
);
const WebTabPane = dynamic(
  () => import("./center-tabs/browser/web-tab-pane").then((module) => module.WebTabPane),
  { ssr: false, loading: DeferredPaneLoading },
);

/** Every shell route a click can open, most-visited first. /chat and
 *  /s/<id> are not listed: their UI is mounted inside AppShell itself. */
const WARM_ROUTES = [
  "/settings/general",
  "/settings/permissions",
  "/agents",
  "/programs",
  "/applications",
  "/skills",
  "/settings/providers",
  "/memory",
  "/tasks",
  "/chats",
  "/projects",
  "/settings/machines",
  "/settings/voice",
  "/settings/keyboard",
  "/settings/appearance",
  "/settings/channels",
  "/settings/search",
  "/settings/memory",
  "/settings/usage",
  "/settings/browser",
  "/settings/features",
  "/settings/versions",
  "/settings/import",
  "/mcp",
  "/plugins",
];

/** Fetch every tab pane's chunk in small idle batches after startup settles
 *  so deferred pane bundles warm without saturating HTTP/1.1's 6-connection
 *  pool or blocking interactive tab switches. */
const DEFERRED_PANE_IMPORTS: Array<() => Promise<unknown>> = [
  () => import("./center-tabs/pages/builtin-tab-pane"),
  () => import("./center-tabs/browser/browser-home-page"),
  () => import("./center-tabs/window/window-tab-pane"),
  () => import("./center-tabs/pages/agent-terminal-tab"),
  () => import("./center-tabs/pages/application-tab-pane"),
  () => import("./center-tabs/files/persistent-file-panes"),
  () => import("./center-tabs/files/file-tab-pane"),
  () => import("./center-tabs/review/review-tab-pane"),
  () => import("./center-tabs/files/files-page"),
  () => import("./center-tabs/pages/new-tab-page"),
  () => import("./center-tabs/pages/terminal-page"),
  () => import("./center-tabs/browser/web-tab-pane"),
];

// Heavy overlay / secondary surfaces load in separate chunks so first shell
// paint stays focused on core chat & navigation.
const PersistentFilePanes = dynamic(
  () => import("./center-tabs/files/persistent-file-panes").then((m) => m.PersistentFilePanes),
  { ssr: false },
);
const VersionNotices = dynamic(
  () => import("./settings/version-notices").then((m) => m.VersionNotices),
  { ssr: false },
);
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
const RewindDialog = dynamic(() => import("./chat/rewind/rewind-dialog").then((m) => m.RewindDialog), { ssr: false });
const RewindPicker = dynamic(() => import("./chat/rewind/rewind-picker").then((m) => m.RewindPicker), { ssr: false });
const PeerSessionPane = dynamic(
  () => import("./chat/pane/peer-session-pane").then((m) => m.PeerSessionPane),
  { ssr: false },
);
// The phone app (Framework7, its stylesheet included) loads only on a phone.
const PhoneApp = dynamic(() => import("./phone/phone-app").then((m) => m.PhoneApp), { ssr: false });
// First-run desktop permission onboarding loads only inside the Electron app.
const FirstRunPermissions = dynamic(
  () => import("./settings/devices/first-run-permissions").then((m) => m.FirstRunPermissions),
  { ssr: false },
);
const CommandPalette = dynamic(
  () => import("./command-palette").then((m) => m.CommandPalette),
  { ssr: false },
);

const LONE_PANE = { left: "0px", top: "0px", width: "100%", height: "100%" };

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

function isChatRoute(pathname: string) {
  return pathname === "/chat" || pathname.startsWith("/s/");
}


export function AppShell({ children }: { children: React.ReactNode }) {
  const router = useAppRouter();
  const pathname = usePathname();
  useLayoutEffect(() => {
    if (completeTabRouteNavigation(pathname)) return;
    useCenterTabs.getState().recordRouteNavigation(pathname);
  }, [pathname]);
  const pathnameRef = useRef(pathname);
  pathnameRef.current = pathname;

  // Desktop notifications open their session; keep-awake follows running sessions.
  useEffect(() => startAttentionBridge(openSession), []);

  // CLI / deep-link session launch (`/chat?open_session=<id>`): strip the query
  // parameter immediately without touching any auth fragment and open the session.
  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const sessionId = params.get("open_session");
    if (!sessionId || !/^[A-Za-z0-9_-]{1,256}$/.test(sessionId)) return;
    params.delete("open_session");
    const nextQuery = params.toString();
    const nextUrl = `${window.location.pathname}${nextQuery ? `?${nextQuery}` : ""}${window.location.hash}`;
    window.history.replaceState(window.history.state, "", nextUrl);
    openSession(sessionId);
  }, []);

  // Background warm-up. Wait until startup settles, then pace pane chunks and
  // route prefetches in small idle batches so they never compete with
  // interactive clicks, tab switches, or HTTP/1.1's 6-connection limit.
  useEffect(() => {
    const win = window as Window & {
      requestIdleCallback?: (cb: () => void, opts?: { timeout?: number }) => number;
      cancelIdleCallback?: (id: number) => void;
    };
    let cancelled = false;
    const timers = new Set<ReturnType<typeof setTimeout>>();
    const idleIds = new Set<number>();
    const scheduleTimer = (fn: () => void, ms: number) => {
      const id = setTimeout(() => {
        timers.delete(id);
        if (!cancelled) fn();
      }, ms);
      timers.add(id);
    };
    const scheduleIdle = (fn: () => void, timeout = 1000) => {
      if (typeof win.requestIdleCallback === "function") {
        const id = win.requestIdleCallback(() => {
          idleIds.delete(id);
          if (!cancelled) fn();
        }, { timeout });
        idleIds.add(id);
        return;
      }
      fn();
    };
    const isProd = process.env.NODE_ENV === "production";
    const paneSpacing = isProd ? 150 : 800;
    const routeBatchSize = isProd ? 2 : 1;
    const routeSpacing = isProd ? 200 : 800;

    function warmPaneBatch(index: number) {
      if (cancelled || index >= DEFERRED_PANE_IMPORTS.length) return;
      const end = Math.min(index + 2, DEFERRED_PANE_IMPORTS.length);
      for (let idx = index; idx < end; idx += 1) {
        DEFERRED_PANE_IMPORTS[idx]()
          .catch((error: unknown) => console.warn("[app-shell] pane chunk preload failed", error));
      }
      if (end < DEFERRED_PANE_IMPORTS.length) {
        scheduleTimer(() => scheduleIdle(() => warmPaneBatch(end)), paneSpacing);
      }
    }

    function warmRouteBatch(i: number) {
      if (cancelled) return;
      let sent = 0;
      while (i < WARM_ROUTES.length) {
        const route = WARM_ROUTES[i];
        i += 1;
        if (route === pathnameRef.current) continue;
        try {
          router.prefetch(route);
        } catch (error) {
          console.warn("[app-shell] route prefetch failed", route, error);
        }
        sent += 1;
        if (sent >= routeBatchSize && i < WARM_ROUTES.length) {
          const next = i;
          scheduleTimer(() => scheduleIdle(() => warmRouteBatch(next)), routeSpacing);
          return;
        }
      }
    }

    const cancelWait = onStartupReady(() => {
      if (cancelled) return;
      scheduleTimer(() => scheduleIdle(() => warmPaneBatch(0)), 600);
      scheduleTimer(() => scheduleIdle(() => warmRouteBatch(0)), 1200);
    });
    return () => {
      cancelled = true;
      cancelWait();
      for (const id of timers) clearTimeout(id);
      timers.clear();
      if (typeof win.cancelIdleCallback === "function") {
        for (const id of idleIds) win.cancelIdleCallback(id);
      }
      idleIds.clear();
    };
  // Once per shell mount. Pathname is read from the ref so a route
  // change does not restart the queue; the slot still skips whatever
  // page is current at that tick.
  }, [router]);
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
  const touchPhone = useTouchPhone();
  const phoneViewport = usePhoneViewport();
  const [startupSettled, setStartupSettled] = useState(false);
  useEffect(() => onStartupReady(() => setStartupSettled(true), 2500), []);
  const hasRewindFlow = useRewindStore((s) => Boolean(s.flow));
  const hasRewindPicker = useRewindStore((s) => Boolean(s.picker));
  const hasWebTabPip = useWebTabPip((s) => Boolean(s.tabId || s.backgroundTabId));
  const hasCanvasOverview = useCanvasOverview((s) => s.mode !== null);
  const [composerMount, setComposerMount] = useState<HTMLElement | null>(null);
  const [welcomeMount, setWelcomeMount] = useState<HTMLElement | null>(null);
  const [messagesMount, setMessagesMount] = useState<HTMLElement | null>(null);
  useLayoutEffect(() => {
    if (touchPhone) {
      setComposerMount(null);
      setWelcomeMount(null);
      setMessagesMount(null);
      return;
    }
    setComposerMount(document.getElementById("composer-mount"));
    setWelcomeMount(document.getElementById("welcome-mount"));
    setMessagesMount(document.getElementById("messages-mount"));
  }, [touchPhone]);

  // A split that dissolves hands its remaining session back to the chat
  // shell, which sat hidden on whichever session was focused last. The
  // route reaches the shell renders later (activeId → URL → store), so
  // switch it in the same tick as the layout; otherwise its first frames
  // show the session that just left.
  useEffect(() => {
    document.addEventListener("visibilitychange", windowVisibilityChanged);
    return () => document.removeEventListener("visibilitychange", windowVisibilityChanged);
  }, []);

  useEffect(() => useCenterTabs.subscribe((s, prev) => {
    const sid = sessionForShellReturn(prev, s);
    if (!sid || !isChatRoute(window.location.pathname)) return;
    runtimeState.currentSessionId = sid;
    useSessionStore.getState().setCurrentConv(sid);
  }), []);

  const lastMarkedRef = useRef<{ sock: WebSocket | null; sid: string | null | undefined }>({
    sock: null,
    sid: undefined,
  });

  // Handle /chat active-session redirect and keep currentSessionId in sync with URL.
  useEffect(() => {
    // /chat under a tab that holds a conversation: the route is handed back
    // to that conversation and this effect runs again for it.
    if (pathname === "/chat" && reopenActiveSessionRoute()) return;

    // Keep `runtimeState.currentSessionId` in lockstep with the Next.js
    // client route. It seeds itself from the URL once at module load;
    // SPA navigations between sessions don't re-run that, so a click on
    // a sidebar conv updates the URL while the id would otherwise stay
    // pinned at whatever the previous ``chat_ack`` wrote — the model
    // picker then sent ``session_id`` of the OLD conv to ``/api/model``.
    try {
      const m = pathname.match(/^\/s\/([^/]+)/);
      const sid = m ? m[1] : null;
      runtimeState.currentSessionId = sid;
      // Keep the React message store's active conversation in lockstep
      // with the route so <MessageList /> shows the right stream. A
      // brand-new chat (/chat → sid null) gets its real id later from
      // the `chat_ack` reducer.
      const sessionStore = useSessionStore.getState();
      if (sid) {
        sessionStore.setCurrentConv(sid);
      } else {
        const tabs = useCenterTabs.getState();
        const active = tabs.tabs.find((tab) => tab.id === tabs.activeId);
        if (active?.kind === "session" && active.draft && active.sessionId) {
          sessionStore.setCurrentDraft(active.sessionId);
        } else {
          sessionStore.setCurrentConv(null);
        }
      }
      // Tell the backend which conversation we're now viewing, so it clears
      // this conv's unread (blue) dot and won't re-mark it unread when a
      // background run here finishes. Opening a conv is otherwise pure
      // client-side routing — this is the only "seen" signal the server gets.
      // (On first load the socket may not be open yet; use-ws's onopen
      // re-sends this for the current conv.)
      if (sid && document.visibilityState !== "hidden") markSessionReadLocally(sid);
      const sock = getSocket();
      if (sock && sock.readyState === WebSocket.OPEN) {
        if (sid !== null || lastMarkedRef.current.sock !== sock || lastMarkedRef.current.sid !== null) {
          sock.send(JSON.stringify({ action: "mark_session_read", session_id: sid }));
          lastMarkedRef.current = { sock, sid };
        }
      }
    } catch {
      /* ignore */
    }

    // New chat route (/chat, no session_id): clear the persisted History
    // graph + Execution Detail panel so the user doesn't see stale
    // content from whatever conversation they were just on. /c/:id
    // reloads both via `load_session` → conversations.ts →
    // renderHistoryGraph + subsequent node click → showDetail.
    if (pathname === "/chat") {
      renderHistoryGraph([], null);

      // Execution Detail panel lives in the right sidebar and is
      // rendered by React (`DetailPanel`). Clearing the store's
      // selection drops it back to the empty state — writing
      // `#detailBody.innerHTML` here would fight React for that node.
      useSessionStore.getState().closeDetail();
    }
    // The React `<Sidebar />` renders nav items synchronously on mount,
    // so depending on `pathname` alone is sufficient now — no need to
    // wait for an async HTML inject before the first .active sync.
  }, [pathname]);

  useEffect(() => {
    // Publish client-side navigation for non-React callers, which would
    // otherwise need `window.location.href` (a full reload killing the shell).
    setNavigate((path: string, replace?: boolean) => replace ? router.replace(path) : router.push(path));

    // Intercept clicks on anchor tags that point to internal paths so they go
    // through the Next.js router instead of a full page reload.
    const onClick = (e: MouseEvent) => {
      if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
      const a = (e.target as HTMLElement)?.closest?.("a[href]") as HTMLAnchorElement | null;
      if (!a) return;
      const href = a.getAttribute("href") || "";
      if (!href.startsWith("/") || href.startsWith("//")) return;
      if (a.target && a.target !== "" && a.target !== "_self") return;
      e.preventDefault();
      router.push(href);
    };
    document.addEventListener("click", onClick);

    // Overlay scrollbars (was shared/scrollbar.js).
    initOverlayScrollbars();

    return () => {
      document.removeEventListener("click", onClick);
    };
  }, [router]);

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
  const showChat = isChatRoute(pathname);
  const paintRows = hostPaintsRows(showChat, sessionPaneIndex, activeTabDagView);
  const hasFileTab = tabs.some((tab) => tab.kind === "file");
  const [mountFilePanes, setMountFilePanes] = useState(hasFileTab);
  useEffect(() => {
    if (hasFileTab && !mountFilePanes) setMountFilePanes(true);
  }, [hasFileTab, mountFilePanes]);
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
  useLayoutEffect(() => { playCanvasTransition(); });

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
      return <FileTabPane projectId={tab.projectId || ""} path={tab.path} sessionId={tab.fileSessionId} readOnly={tab.readOnly} previewSessionId={tab.previewOwnerSessionId} />;
    }
    if (tab.kind === "web") {
      return <WebTabPane tabId={tab.id} url={tab.url ?? ""} suspended={!liveWebIds.has(tab.id)} />;
    }
    if (tab.kind === "application" && tab.applicationInstanceId) {
      return <ApplicationTabPane instanceId={tab.applicationInstanceId} />;
    }
    if (tab.kind === "window") return <WindowTabPane tabId={tab.id} windowId={tab.nativeWindowId} app={tab.nativeWindowApp} />;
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
      if (tab.page === "terminal") return <TerminalPage preset="shell" />;
      if (tab.page === "claude") return <TerminalPage preset="claude" />;
      return <BuiltinTabPane page={tab.page} />;
    }
    return null;
  }

  // A touch phone gets a phone app's structure (components/phone/), not
  // this window: every hook above still runs, so routing, the socket and
  // the stores behave as on the desktop.
  if (touchPhone) {
    return (
      <>
        <PhoneApp>{children}</PhoneApp>
        <PhoneShell drawers={false} />
        <LegacyTopbarBridge />
        <ToastHost />
        <ConnectionBanner />
        {startupSettled ? <BuiltinAgentLanguage /> : null}
        {startupSettled ? <VersionNotices /> : null}
        {hasRewindFlow ? <RewindDialog /> : null}
        {hasRewindPicker ? <RewindPicker /> : null}
      </>
    );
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
      <div className="app">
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
            data-center-view={activeTabDagView ? "dag" : "session"}
            style={
              sessionPaneIndex >= 0
                ? centerPaneStyle(sessionPaneIndex)
                : activePeerIndex >= 0
                  ? { ...centerPaneStyle(activePeerIndex), zIndex: 4 }
                  : { display: "none" }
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
            <PersistentFilePanes tabs={tabs} layouts={new Map(panes.flatMap((pane, index) => pane.kind === "session" ? [] : [[pane.tabId, { className: centerPaneClassName(index), style: centerPaneStyle(index) }]]))} activeFileIds={new Set(panes.flatMap((pane) => pane.kind === "session" ? [] : tabs.find((tab) => tab.id === pane.tabId)?.kind === "file" ? [pane.tabId] : []))} />
          ) : null}
          {showChat && (startupSettled || hasWebTabPip) ? <WebTabPip /> : null}
          {showChat && startupSettled ? <AppPreviewPip /> : null}
          {showChat && tabs.length === 0 ? <EmptyCenter /> : null}
          {showChat && (startupSettled || hasCanvasOverview) ? <CanvasOverview /> : null}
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
      {startupSettled || phoneViewport ? <PhoneShell /> : null}
      {composerMount && createPortal(profiled("Composer", <FocusedComposer />), composerMount)}
      {welcomeMount && createPortal(<WelcomeScreen />, welcomeMount)}
      {messagesMount && createPortal(profiled("MessageList", <MessageList paintRows={paintRows} />), messagesMount)}
      {messagesMount && startupSettled ? <CodeRainArrivals mount={messagesMount} /> : null}
      {/* Headless — keeps the legacy topbar-updater wrappers installed
         (status / branch / agent state → zustand store) now that the
         visible topbar row is gone. Must live outside the chat-route
         conditional so the wrappers survive route switches. */}
      <LegacyTopbarBridge />
      {/* App-wide transient toasts — mounted at the shell so they show on
         every route (chat AND settings), not just where the TopBar is. */}
      <ToastHost />
      {isDesktop ? <ZoomIndicator /> : null}
      <ConnectionBanner />
      {startupSettled ? <BuiltinAgentLanguage /> : null}
      {isDesktop && startupSettled ? <FirstRunPermissions /> : null}
      {startupSettled ? <VersionNotices /> : null}
      {hasRewindFlow ? <RewindDialog /> : null}
      {hasRewindPicker ? <RewindPicker /> : null}
      {startupSettled ? <CommandPalette /> : null}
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
