"use client";

/**
 * What the app does whichever window it draws, the desktop's
 * (components/app-shell.tsx) or the phone's (components/phone/phone-root.tsx):
 * the route and the current conversation, the reads ahead, the desktop's and
 * the page's own signals, and the notices over the page. Neither window's code
 * is imported here: each device loads its own (app/(shell)/layout.tsx).
 */
import { memo, useEffect, useLayoutEffect, useRef, type ReactNode } from "react";
import dynamic from "next/dynamic";
import { usePathname } from "next/navigation";
import { useAppRouter } from "@/lib/nav/use-app-router";
import { BuiltinAgentLanguage } from "@/lib/agents/agents-query";
import { shellPart, shellParts } from "./shell-part";
import { ReportProblem } from "./support/report-problem-shell";
import { ToastHost } from "./ui/toast-host";
import { ConnectionBanner } from "./ui/connection-banner";
import { noteOpened } from "@/lib/runtime-bridge/session/opened-conversation";
import { sessionForShellReturn } from "@/lib/tabs/navigation/shell-session";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { useSessionStore } from "@/lib/session-store";
import { watchPrivateChats } from "@/lib/chat/private-chat-end";
import { useRewindStore } from "@/lib/chat/rewind/rewind-store";
import { useOwnComputers } from "@/lib/own-computers/own-computers-state";
import { useReplyNote } from "@/lib/knowledge/note-from-reply";
import { useShareDialog } from "@/lib/share/share-dialog-state";
import { isLocalConversation } from "@/lib/chat/run/local-running";
import {
  installNativeWindowBridge,
  resolveWatchedNativeWindowSession,
  watchNativeWindowSession,
} from "@/lib/browser/control/native-window-store";
import { getSocket } from "@/lib/net/ws/socket";
import { markSessionReadLocally, windowVisibilityChanged } from "@/lib/net/ws/session-list-requests";
import { completeTabRouteNavigation } from "@/lib/tabs/navigation/route";
import { setNavigate } from "@/lib/nav/navigate";
import { startAttentionBridge } from "@/lib/desktop/attention";
import { showNamedConversation } from "@/lib/desktop/small-window-holders";
import { useAppLanguage } from "@/lib/desktop/use-app-language";
import { useInterfaceSync } from "@/lib/interface-view/use-interface-sync";
import { isChatRoute, useChatShown } from "@/lib/tabs/navigation/chat-shown";
import { openSession, reopenActiveSessionRoute } from "@/lib/tabs/navigation/open-session";
import { renderHistoryGraph } from "@/lib/runtime-bridge/dag";
import { initOverlayScrollbars } from "@/lib/runtime-bridge/dom/scrollbar";
import { readAhead } from "@/lib/net/read-ahead";
import { showing } from "@/lib/net/ws/shown-conversations";
import { onStartupReady } from "@/lib/net/startup-ready";
import { useStartupReady } from "@/lib/net/use-startup-ready";

/** Every shell route a click can open, most-visited first. /chat and
 *  /s/<id> are not listed: both windows hold their UI themselves. */
const WARM_ROUTES = [
  "/settings/general",
  "/settings/permissions",
  "/agents",
  "/programs",
  "/applications",
  "/skills",
  "/settings/providers",
  "/settings/harnesses",
  "/memory",
  "/tasks",
  "/history",
  "/chats",
  "/projects",
  "/research",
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
  "/settings/hooks",
  "/settings/backup",
  "/settings/storage",
  "/settings/shares",
  "/mcp",
  "/plugins",
  "/knowledge",
];

const VersionNotices = dynamic(
  () => import("./settings/version-notices").then((m) => m.VersionNotices),
  { ssr: false },
);
const DiskNotices = dynamic(
  () => import("./settings/disk-notices").then((m) => m.DiskNotices),
  { ssr: false },
);
const ViewQuestion = dynamic(
  () => import("./interface-view/view-question").then((m) => m.ViewQuestion),
  { ssr: false },
);
/** A tab pane whose code is still on its way: the empty pane, no text. Read
 *  once the shell has settled, so normally seen only for a tab restored at start. */
export const PENDING_PANE = <div className="h-full" data-pane-pending="" />;

export const FileTabPane = shellPart(() => import("./center-tabs/files/file-tab-pane").then((m) => m.FileTabPane), PENDING_PANE);
export const ReviewTabPane = shellPart(() => import("./center-tabs/review/review-tab-pane").then((m) => m.ReviewTabPane), PENDING_PANE);
export const RunTabPane = shellPart(() => import("./center-tabs/run/run-tab-pane").then((m) => m.RunTabPane), PENDING_PANE);
// Opened by a click: read ahead with the panes.
const RewindDialog = shellPart(() => import("./chat/rewind/rewind-dialog").then((m) => m.RewindDialog));
const ContinueElsewhere = shellPart(() => import("./own-computers/continue-dialog").then((m) => m.ContinueElsewhere));
const ShareDialog = shellPart(() => import("./share/share-dialog").then((m) => m.ShareDialog));
const ReplyNoteDialog = dynamic(() => import("./knowledge/reply-note-dialog").then((m) => m.ReplyNoteDialog), { ssr: false });
const RewindPicker = shellPart(() => import("./chat/rewind/rewind-picker").then((m) => m.RewindPicker));

/** Runs the app under either window and returns the route. */
export function useAppCore(): string {
  const router = useAppRouter();
  const pathname = usePathname();
  useEffect(() => { useChatShown.setState({ shown: isChatRoute(pathname) }); }, [pathname]);
  useLayoutEffect(() => {
    if (completeTabRouteNavigation(pathname)) return;
    useCenterTabs.getState().recordRouteNavigation(pathname);
  }, [pathname]);
  const pathnameRef = useRef(pathname);
  pathnameRef.current = pathname;

  // Desktop notifications open their session; keep-awake follows running sessions.
  useEffect(() => startAttentionBridge((sessionId) => { void showNamedConversation(sessionId, openSession); }), []);
  useAppLanguage();
  useEffect(() => { installNativeWindowBridge(); }, []);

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

  // A link that prepares a new conversation (`/chat?new=1&message=…`): the query leaves the
  // address first, so a reload does not prepare it again.
  useEffect(() => {
    if (window.location.pathname !== "/chat" || !new URLSearchParams(window.location.search).has("new")) return;
    const link = window.location.href;
    const url = new URL(link);
    for (const key of ["new", "message", "project", "model"]) url.searchParams.delete(key);
    window.history.replaceState(window.history.state, "", `${url.pathname}${url.search}${url.hash}`);
    void import("@/lib/chat/chat-link/open-chat-link").then((m) => m.openChatLink(link));
  }, []);

  // Background warm-up. Wait until startup settles, then pace the shell parts and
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
    const partSpacing = isProd ? 150 : 800;
    const routeBatchSize = isProd ? 2 : 1;
    const routeSpacing = isProd ? 200 : 800;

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
          console.warn("[app-core] route prefetch failed", route, error);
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
      const later = (next: () => void, ms: number) => scheduleTimer(() => scheduleIdle(next), ms);
      later(() => {
        void readAhead(shellParts(), { later, spacing: partSpacing }).then((quick) => {
          if (quick) warmRouteBatch(0);
        });
      }, 600);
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

  useEffect(() => {
    document.addEventListener("visibilitychange", windowVisibilityChanged);
    return () => document.removeEventListener("visibilitychange", windowVisibilityChanged);
  }, []);

  // A split that dissolves hands its remaining session back to the chat
  // shell, which sat hidden on whichever session was focused last. The
  // route reaches the shell renders later (activeId → URL → store), so
  // switch it in the same tick as the layout; otherwise its first frames
  // show the session that just left.
  useEffect(() => useCenterTabs.subscribe((s, prev) => {
    const sid = sessionForShellReturn(prev, s);
    if (!sid || !isChatRoute(window.location.pathname)) return;
    noteOpened(sid);
    useSessionStore.getState().setCurrentConv(sid);
  }), []);

  // A private chat is deleted when its tab is closed.
  useEffect(() => watchPrivateChats(), []);

  const lastMarkedRef = useRef<{ sock: WebSocket | null; sid: string | null | undefined }>({
    sock: null,
    sid: undefined,
  });

  // Handle /chat active-session redirect and keep currentSessionId in sync with URL.
  useEffect(() => {
    // /chat under a tab that holds a conversation: the route is handed back
    // to that conversation and this effect runs again for it.
    if (pathname === "/chat" && reopenActiveSessionRoute()) return;

    // Keep the current conversation in lockstep with the client route: a
    // click on a sidebar conversation updates the URL only.
    try {
      const m = pathname.match(/^\/s\/([^/]+)/);
      const sid = m ? m[1] : null;
      noteOpened(sid);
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
          sock.send(JSON.stringify(showing(sock, { action: "mark_session_read", session_id: sid })));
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

  return pathname;
}

/** Subscribes to the watched native-window session in an isolated leaf so
 *  `useAppCore` (and therefore `AppShell`) never re-renders on `currentSessionId`
 *  or unrelated tab updates. */
const NativeWindowSessionWatcher = memo(function NativeWindowSessionWatcher() {
  const currentSessionId = useSessionStore((s) => s.currentSessionId);
  const watchedNativeSessionId = useCenterTabs((s) => {
    const { tabs, activeId } = s;
    return resolveWatchedNativeWindowSession(tabs, activeId, currentSessionId);
  });
  // The window an Agent operates floats over the page: read after what the page shows.
  useEffect(() => {
    let stop: (() => void) | undefined;
    const cancel = onStartupReady(() => {
      stop = watchNativeWindowSession(
        watchedNativeSessionId,
        undefined,
        isLocalConversation(watchedNativeSessionId ?? "", useSessionStore.getState().conversations),
      );
    });
    return () => { cancel(); stop?.(); };
  }, [watchedNativeSessionId]);
  return null;
});

/** What the first screen does not show: drawn once that has its content, or
 *  at once when `now` says it is in use. */
export function AfterStartup({ now = false, children }: { now?: boolean; children: ReactNode }) {
  const settled = useStartupReady();
  return settled || now ? children : null;
}

/** The two view settings, and the question of the first start which view fits. */
function InterfaceSync() {
  return useInterfaceSync() ? <AfterStartup><ViewQuestion /></AfterStartup> : null;
}

/** App-wide notices and the dialogs a page opens through a store, on every
 *  route of the desktop window and of the phone. */
export function AppNotices() {
  const hasRewindFlow = useRewindStore((s) => Boolean(s.flow));
  const hasRewindPicker = useRewindStore((s) => Boolean(s.picker));
  const continues = useOwnComputers((s) => Boolean(s.asked) || s.followed.length > 0);
  const sharing = useShareDialog((s) => s.target !== null);
  const addingNote = useReplyNote((s) => s.text !== null);
  return (
    <>
      <NativeWindowSessionWatcher />
      <InterfaceSync />
      <ToastHost />
      <ConnectionBanner />
      <AfterStartup>
        <BuiltinAgentLanguage />
        <VersionNotices />
        <DiskNotices />
      </AfterStartup>
      {continues ? <ContinueElsewhere /> : null}
      {hasRewindFlow ? <RewindDialog /> : null}
      {hasRewindPicker ? <RewindPicker /> : null}
      {sharing ? <ShareDialog /> : null}
      {addingNote ? <ReplyNoteDialog /> : null}
      <ReportProblem />
    </>
  );
}
