"use client";
import { requestSessionLoad } from "@/lib/runtime-bridge/session/session-load";

import { memo, useEffect } from "react";
import { usePathname } from "next/navigation";

import { usePendingRunFunction } from "@/lib/execution/use-pending-run-function";
import { useWS } from "@/lib/net/ws/use-ws";
import { reopenActiveSessionRoute } from "@/lib/tabs/navigation/open-session";
import { runtimeState, getSocket } from "@/lib/runtime-bridge/state";
import { holdsHistoryWindow, useSessionHistory } from "@/lib/chat/history/session-history";
import { useSessionStore } from "@/lib/session-store";
import {
  newSession,
  focusLoadedSession,
  renderSessionMessages,
} from "@/lib/runtime-bridge/session/conversations";
import { showHistorySkeleton } from "@/lib/runtime-bridge/dag/pipeline";
import { peerPresentsSession } from "@/lib/runtime-bridge/session/session-history-loader";

type Page = "chat" | "settings" | "chats";

// Memoized: the shell redraws on every tab and route change, and this takes no part in those.
export const PageShell = memo(function PageShell({ page }: { page: Page }) {
  const pathname = usePathname();

  useEffect(() => {
    return () => {
      try {
        const sock = getSocket();
        if (sock) {
          sock.onclose = null;
          sock.close();
        }
      } catch {
        // ignore
      }
      if (runtimeState.reconnectTimer) {
        clearTimeout(runtimeState.reconnectTimer);
        runtimeState.reconnectTimer = null;
      }
    };
  }, [page]);

  // Lightweight path-change handler: on chat pages, when the URL's
  // conv id changes, we reuse the already-open WebSocket + keep the
  // DOM mounted. Two fast paths to avoid WS-roundtrip lag:
  //   * known conv — render from the local cache immediately, server
  //     reply later overwrites with canonical state
  //   * new chat (/chat) — call newSession() which resets the
  //     chat area in place (welcome screen + cleared state)
  // SPA hand-off from /programs → /chat lives in its own hook —
  // see lib/execution/use-pending-run-function.ts.
  usePendingRunFunction(pathname, true);

  // Own the chat WebSocket lifecycle (slice A of the WS-layer
  // migration). PageShell is only ever instantiated as the chat shell,
  // and mounted once for the session, so this opens exactly one
  // socket. The legacy `init.js` no longer calls `connect()`.
  useWS();

  useEffect(() => {
    if (page !== "chat") return;
    // Only react when the URL is on a chat route. SPA-routing away
    // (e.g. user clicks Functions from /s/<id>) leaves this PageShell
    // mounted for one tick before the new route's PageShell takes
    // over; without this guard, that tick would call newSession()
    // and rewrite the URL back to /chat.
    if (pathname !== "/chat" && !pathname.startsWith("/s/")) return;
    const m = pathname.match(/^\/s\/([^/]+)/);
    const target = m ? m[1] : null;
    if (runtimeState.currentSessionId === target) return;
    // /chat under a tab that holds a conversation goes back to it.
    if (target === null && reopenActiveSessionRoute()) return;
    runtimeState.currentSessionId = target;

    if (target === null) {
      // /chat — reset in-place (welcome screen, clear messages, state).
      newSession();
      return;
    }

    // A chat this tab already read draws at once from its view; the WS
    // reply below still brings it up to date. A chat with no read view
    // (a sidebar entry only) shows the skeleton until loadSessionData
    // clears it, instead of flashing the welcome screen for a frame.
    const cached = runtimeState.conversations[target];
    const store = useSessionStore;
    if (
      cached
      && holdsHistoryWindow(useSessionHistory.getState().pages[target])
      && (store.getState().messageOrder[target]?.length ?? 0) > 0
    ) {
      try { renderSessionMessages(cached as never); } catch {}
      try { store.getState().setTranscriptLoading(null); } catch {}
      // A split pane already shows this session through its own live,
      // windowed read, so focusing it moves only the focus bookkeeping.
      if (peerPresentsSession(target)) {
        try { focusLoadedSession(target); } catch {}
        return;
      }
    } else {
      try {
        store.getState().setTranscriptLoading(target);
        store.getState().setWelcomeVisible(false);
      } catch {}
      // Clear the DAG panel to a skeleton too — otherwise the previous
      // session's graph lingers next to the transcript skeleton.
      try { showHistorySkeleton(); } catch {}
    }
    requestSessionLoad({ action: "load_session", session_id: target });
  }, [page, pathname]);

  return (
    <div style={{ display: "contents" }}>
      <div className="main">
        <div id="chatView">
          <div className="chat-area" id="chatArea">
            <div className="chat-messages" id="chatMessages">
              <div id="messages-mount" style={{ display: "contents" }} />
              <div id="welcome-mount" style={{ display: "contents" }} />
            </div>
          </div>
          <div id="composer-mount" />
        </div>
      </div>
    </div>
  );
});
