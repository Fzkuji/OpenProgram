"use client";

/**
 * The page's one WebSocket: opening it signed in, keeping it alive, opening
 * it again, and what each connection asks for first. What its frames mean
 * stands in `frames/`, one file per subject.
 */
import { useEffect } from "react";
import { HISTORY_PROTOCOL, beginHistoryConnection } from "@/lib/chat/history/session-history";
import { clearAdmissionObservations } from "@/lib/chat/send/chat-admission";
import { showToast } from "@/lib/format-utils/toast";
import { interfaceWindowId } from "@/lib/framework/connection";
import { onLocaleChange, pageLocale, translateText } from "@/lib/i18n";
import { callMobile, mobileBridge } from "@/lib/mobile/bridge";
import { cachedSessionList, restoreCachedSessionList } from "@/lib/mobile/session-list-cache";
import { ownerAuthJustBootstrapped, waitForOwnerAuthBootstrap } from "@/lib/net/auth/owner-auth-bootstrap";
import { recoverOwnerAuth } from "@/lib/net/auth/owner-auth-recovery";
import { loadExecutionCursors } from "@/lib/net/execution/execution-cursor";
import { createExecutionRecovery } from "@/lib/net/execution/execution-recovery";
import { isLoopbackHost } from "@/lib/net/loopback-host";
import { clearSessionByMsgId } from "@/lib/net/ws/chat-stream";
import { createSocketFrameReader, type WsFrame } from "@/lib/net/ws/history-fragments";
import { socketClosed, socketOpened } from "@/lib/net/ws/missed-since-load";
import { SESSION_LIST_FIELDS } from "@/lib/net/ws/session-list-requests";
import { showing } from "@/lib/net/ws/shown-conversations";
import { flushTextFrames } from "@/lib/net/ws/text-frames";
import { returnSendsOnPageHide, settleSendsOnDisconnect } from "@/lib/net/ws/unacked-sends";
import { forgetWorkerCapabilities } from "@/lib/net/ws/worker-capabilities";
import { disposeWsRequests } from "@/lib/net/ws/ws-request";
import { drainAllChannelRollbacks } from "@/lib/runtime-bridge/actions/draft-channel-choice";
import { setWelcomeVisible } from "@/lib/runtime-bridge/helpers";
import { loadAgentSettings } from "@/lib/runtime-bridge/providers";
import { handleSessionsList } from "./frames/session-list";
import {
  applyConversationChannelState,
  disposeConversationListReads,
  invalidateChannelAccountsCache,
} from "@/lib/runtime-bridge/session/conversations";
import { disposeSessionLoads, requestSessionLoad } from "@/lib/runtime-bridge/session/session-load";
import { getSocket, setSocket, showConnection } from "@/lib/net/ws/socket";
import { useSessionStore } from "@/lib/session-store";
import { receiveFrame } from "./frames";
import type { Frame, FrameConnection } from "./frames/frame";

// A window has one shared socket. A replacement shell can mount before
// React cleans up its predecessor, including during authentication.
let disposeOwner: (() => void) | undefined;

export function useWS(): void {
  useEffect(() => {
    disposeOwner?.();
    disposeOwner = dispose;
    let socket: WebSocket | null = null;
    let reconnectTimer: ReturnType<typeof setTimeout> | null = null;
    let stopped = false;
    let authNoticeShown = false;
    let connectGeneration = 0;
    // The last time this socket heard anything.
    let heardAt = 0;
    let wakeCheck: ReturnType<typeof setTimeout> | undefined;
    let historyDeadline: ReturnType<typeof setTimeout> | undefined;
    let recovery: ReturnType<typeof createExecutionRecovery> | undefined;
    let connectionAbort: AbortController | null = null;
    let hasConnectedOnce = false;
    let releaseConnection: (() => boolean) | undefined;

    // The Worker's sentences follow the page when its language is changed.
    const stopLanguage = onLocaleChange((language) => {
      if (socket?.readyState === WebSocket.OPEN) socket.send(JSON.stringify({ action: "client_language", language }));
    });

    function owns(connection: WebSocket | null): connection is WebSocket {
      return !stopped && connection !== null && socket === connection && getSocket() === connection;
    }

    const isDesktopApp = (): boolean => {
      if (typeof window === "undefined") return false;
      const desktop = (
        window as unknown as {
          openprogramDesktop?: {
            refreshOwnerAuth?: unknown;
            auth?: { refreshOwnerToken?: unknown };
          };
        }
      ).openprogramDesktop;
      return (
        typeof desktop?.refreshOwnerAuth === "function"
        || typeof desktop?.auth?.refreshOwnerToken === "function"
      );
    };

    function connect(): void {
      if (stopped || socket) return;
      void connectAuthenticated();
    }

    async function connectAuthenticated(): Promise<void> {
      const generation = ++connectGeneration;
      connectionAbort?.abort();
      const attemptAbort = new AbortController();
      connectionAbort = attemptAbort;
      if (stopped) return;
      if (hasConnectedOnce || isDesktopApp()) showConnection();
      try {
        await waitForOwnerAuthBootstrap();
        if (stopped || generation !== connectGeneration) return;
        // Skip the extra /api/auth/session HTTP probe when #token= or #pair=
        // just exchanged for a cookie moments ago on initial socket connect.
        if (!(generation === 1 && ownerAuthJustBootstrapped())) {
          const probe = await fetch("/api/auth/session", {
            signal: attemptAbort.signal,
            credentials: "same-origin",
            cache: "no-store",
            redirect: "error",
          });
          if (stopped || generation !== connectGeneration) return;
          if (probe.status === 401) {
            const inApp = isDesktopApp();
            const recovered = await recoverOwnerAuth({ signal: attemptAbort.signal });
            if (stopped || generation !== connectGeneration) return;
            if (recovered) {
              authNoticeShown = false;
            } else {
              showConnection();
              if (mobileBridge()) {
                // Reachable, and the credential refused: the device was
                // revoked. The app takes the user back to pairing.
                callMobile("signedOut");
                return;
              }
              if (!authNoticeShown) {
                authNoticeShown = true;
                // The worker mints a new owner token each time it starts. The
                // App retries across the Worker settle window; only surface the
                // expiry notice if recovery genuinely failed after settling.
                showToast(inApp
                  ? translateText(
                    "Owner authentication expired. Reopen OpenProgram to continue.",
                    "所有者认证已过期。请重新打开 OpenProgram 后再继续。",
                  )
                  : translateText(
                    "This page isn't signed in, so it can't load providers, models or agents. Run `openprogram web` in a terminal to open it signed in (`openprogram dev open` for the development instance).",
                    "这个页面没有登录，读不到 Provider、模型和 Agent。在终端运行 `openprogram web`，会打开已登录的页面（开发版用 `openprogram dev open`）。",
                  ), { tone: "error", duration: 20000 });
              }
              if (!stopped) reconnectTimer = setTimeout(connect, 5000);
              return;
            }
          }
        }
      } catch {
        /* Probe failure is not fatal; the WebSocket handshake still reports auth. */
      }
      if (stopped || generation !== connectGeneration) return;
      const proto = location.protocol === "https:" ? "wss:" : "ws:";
      const FRAME_BUDGET_MS = 6;
      const MIN_SYNC_FRAMES_PER_SLICE = 8;
      const pendingFrames: WsFrame[] = [];
      let drainRafId = 0;
      let drainTimerId: ReturnType<typeof setTimeout> | null = null;
      let sliceWindowStart = 0;
      let sliceSpentMs = 0;
      let sliceFrameCount = 0;

      const cancelPendingFrameDrain = () => {
        if (drainRafId) {
          globalThis.cancelAnimationFrame?.(drainRafId);
          drainRafId = 0;
        }
        if (drainTimerId !== null) {
          clearTimeout(drainTimerId);
          drainTimerId = null;
        }
        pendingFrames.length = 0;
      };

      const processFrame = (frame: WsFrame) => {
        try {
          receiveFrame(frame as Frame, frames);
        } catch (err) {
          console.error("[useWS] frame handler error:", err);
        }
      };

      const schedulePendingFrameDrain = () => {
        if (drainRafId || drainTimerId !== null) return;
        const hidden = typeof document !== "undefined" && document.visibilityState === "hidden";
        if (!hidden && typeof globalThis.requestAnimationFrame === "function") {
          drainRafId = globalThis.requestAnimationFrame(() => {
            drainPendingFrames();
          });
          // Arm a bounded fallback timer alongside rAF so hiding, minimizing,
          // or Space-switching the App window mid-burst never stalls WS frames.
          drainTimerId = setTimeout(() => {
            drainPendingFrames();
          }, 32);
        } else {
          drainTimerId = setTimeout(() => {
            drainPendingFrames();
          }, 0);
        }
      };

      const drainPendingFrames = () => {
        if (drainRafId) {
          globalThis.cancelAnimationFrame?.(drainRafId);
          drainRafId = 0;
        }
        if (drainTimerId !== null) {
          clearTimeout(drainTimerId);
          drainTimerId = null;
        }
        if (!owns(connection)) {
          cancelPendingFrameDrain();
          return;
        }
        sliceWindowStart = nowFn();
        sliceSpentMs = 0;
        sliceFrameCount = 0;
        while (pendingFrames.length > 0) {
          if (!owns(connection)) {
            cancelPendingFrameDrain();
            return;
          }
          const t0 = nowFn();
          processFrame(pendingFrames.shift()!);
          sliceSpentMs += Math.max(0, nowFn() - t0);
          sliceFrameCount += 1;
          if (
            pendingFrames.length > 0
            && sliceFrameCount >= MIN_SYNC_FRAMES_PER_SLICE
            && sliceSpentMs >= FRAME_BUDGET_MS
          ) {
            schedulePendingFrameDrain();
            return;
          }
        }
      };
      // In the phone app the page is not on the computer's origin: the app
      // names the socket's address and its credential subprotocol.
      const mobile = mobileBridge();
      socket = mobile
        ? new WebSocket(mobile.socket.url, mobile.socket.protocols)
        : new WebSocket(proto + "//" + location.host + "/ws");
      const connection = socket;
      const nowFn = typeof performance !== "undefined" ? () => performance.now() : Date.now;
      // Parsing the frame counts toward the slice's budget.
      let receivedAt = 0;
      const reader = createSocketFrameReader(connection, received => {
        if (!owns(connection)) return;
        // Preserve strict FIFO frame ordering whenever an earlier burst slice
        // is already queued for the next animation frame.
        if (pendingFrames.length > 0) {
          pendingFrames.push(...received);
          schedulePendingFrameDrain();
          return;
        }
        const canDefer = typeof globalThis.requestAnimationFrame === "function";
        const t0 = receivedAt;
        if (t0 - sliceWindowStart >= 8) {
          sliceWindowStart = t0;
          sliceSpentMs = 0;
          sliceFrameCount = 0;
        }
        if (canDefer && sliceFrameCount >= MIN_SYNC_FRAMES_PER_SLICE && sliceSpentMs >= FRAME_BUDGET_MS) {
          pendingFrames.push(...received);
          schedulePendingFrameDrain();
          return;
        }
        processFrame(received[0]);
        // Frames held back by a rebuilt reply run in a later task: a request
        // awaiting that reply first applies it, and they apply on top of it.
        if (received.length > 1 && owns(connection)) {
          pendingFrames.push(...received.slice(1));
          schedulePendingFrameDrain();
        }
        sliceSpentMs += Math.max(0, nowFn() - t0);
        sliceFrameCount += 1;
      });
      recovery?.dispose();
      const connectionRecovery = createExecutionRecovery({
        send: request => {
          if (!owns(connection) || connection.readyState !== WebSocket.OPEN) throw new Error("Connection closed");
          connection.send(JSON.stringify(request));
        },
        schedule: (callback, delay) => setTimeout(callback, delay),
        cancel: timer => clearTimeout(timer),
      });
      recovery = connectionRecovery;
      const frames: FrameConnection = {
        socket: connection,
        current: () => owns(connection),
        send: request => { if (owns(connection)) connection.send(JSON.stringify(request)); },
        signal: attemptAbort.signal,
        recovery: connectionRecovery,
        conversationAnswered: () => {
          clearTimeout(historyDeadline);
          connectionRecovery.start();
        },
      };
      setSocket(socket);
      forgetWorkerCapabilities();
      showConnection();

      socket.onopen = () => {
        if (!owns(connection)) return;
        beginHistoryConnection();
        hasConnectedOnce = true;
        authNoticeShown = false;
        socket?.send(JSON.stringify({ action: "framework_interface_register", window_id: interfaceWindowId(), language: pageLocale() }));
        invalidateChannelAccountsCache();
        showConnection();
        window.dispatchEvent(new CustomEvent("op:browser-connection", { detail: { connected: true } }));
        if (reconnectTimer) {
          clearTimeout(reconnectTimer);
          reconnectTimer = null;
        }
        // The app-shell route effect made the URL's conversation current: send agent_settings + the initial
        // session load so badges + transcript reflect the right conv. A
        // conversation brings its settings with it (loadSessionData).
        if (!useSessionStore.getState().currentSessionId) void loadAgentSettings();
        // Changes told while the socket was down were lost: after a drop
        // every topic a window listens to reads again, and every active
        // query once (lib/query-client.ts); the first open reads again only
        // what the Worker says changed since the page loaded.
        socketOpened(frame => socket?.send(JSON.stringify(frame)));
        window.dispatchEvent(new CustomEvent("op:provider-models-changed", {
          detail: { provider: "" },
        }));
        const desktopWindowId = (
          window as unknown as { openprogramDesktop?: { windowId?: string } }
        ).openprogramDesktop?.windowId;
        if (desktopWindowId) {
          socket?.send(JSON.stringify({
            action: "webtab_register", window_id: desktopWindowId,
          }));
        }
        // Before the focus below: a fresh socket counts as visible, and a
        // reconnect in a background window must not read the open chat.
        connection.send(JSON.stringify(showing(connection, {
          action: "set_window_hidden", hidden: document.visibilityState === "hidden",
        })));
        socket?.send(JSON.stringify({
          action: "list_sessions",
          history_version: HISTORY_PROTOCOL,
          fields: SESSION_LIST_FIELDS,
          include_archived: false,
          limit: 150,
        }));
        // A run's step ("Compacting context…") ends with a frame of its
        // own, which a socket that was down may have missed: the step is
        // dropped here. A compaction still going then reads as an ordinary
        // running turn until it ends.
        {
          const store = useSessionStore.getState();
          for (const [sid, task] of Object.entries(store.runningTasks)) {
            if (!task?.phase || task.op_kind === "compact") continue;
            const { phase: _phase, ...rest } = task;
            store.setRunningTaskFor(sid, rest, "never");
          }
        }
        // Turns already going announced themselves before this socket
        // opened: ask which conversations run (the `running_sessions` frame).
        socket?.send(JSON.stringify({ action: "get_running_sessions" }));
        // Machine changes broadcast while disconnected were missed;
        // the reply lands in the `machines` frame.
        socket?.send(JSON.stringify({ action: "list_machines" }));
        const shown = useSessionStore.getState().currentSessionId;
        if (shown) {
          clearTimeout(historyDeadline);
          historyDeadline = setTimeout(() => connectionRecovery.start(), 15_000);
          requestSessionLoad({
              action: "load_session",
              session_id: shown,
            });
          // Re-establish "viewing this conv" focus + clear any unread (blue
          // status dot) that accrued while the socket was disconnected.
          socket?.send(
            JSON.stringify({
              action: "mark_session_read",
              session_id: shown,
            }),
          );
        }
        for (const cursor of loadExecutionCursors()) {
          connectionRecovery.request(cursor.execution_id, cursor.next_sequence - 1);
        }
        // The first transcript unblocks recovery. An empty/new chat has no
        // transcript request to wait for.
        if (!shown) connectionRecovery.start();
        // A queue item whose socket write failed is retained in renderer
        // memory. Query background sessions without load_session: loading a
        // transcript also changes this socket's focused-session marker.
        void import("@/lib/chat/send/send-queue").then((m) => {
          if (!owns(connection)) return;
          const queued = Object.keys(m.useSendQueue.getState().queues);
          const focused = useSessionStore.getState().currentSessionId;
          for (const sid of new Set(queued.filter((id) => id !== focused))) {
            socket?.send(JSON.stringify({ action: "get_run_state", session_id: sid }));
          }
        });
      };

      socket.onmessage = (e) => {
        if (!owns(connection)) return;
        heardAt = Date.now();
        receivedAt = nowFn();
        try {
          reader.receive(String(e.data));
        } catch (err) {
          console.error("[useWS] onmessage parse error:", err);
        }
      };

      // Release before retrying, even when the native close event is late
      // or the page unmounts. Only the owner can settle shared sends.
      const release = () => {
        if (socket !== connection) return false;
        socket = null;
        releaseConnection = undefined;
        recovery = undefined;
        attemptAbort.abort();
        clearTimeout(wakeCheck);
        clearTimeout(historyDeadline);
        cancelPendingFrameDrain();
        connectionRecovery.dispose();
        disposeSessionLoads(connection);
        disposeConversationListReads(connection);
        disposeWsRequests(connection);
        reader.clear();
        if (getSocket() !== connection) return false;
        setSocket(null);
        socketClosed();
        flushTextFrames();
        clearSessionByMsgId();
        clearAdmissionObservations();
        forgetWorkerCapabilities();
        settleSendsOnDisconnect();
        invalidateChannelAccountsCache();
        for (const [sid, snap] of drainAllChannelRollbacks() ?? []) {
          applyConversationChannelState(sid, snap, { refresh: true });
        }
        showConnection();
        window.dispatchEvent(new CustomEvent("op:browser-connection", { detail: { connected: false } }));
        return true;
      };
      releaseConnection = release;
      socket.onclose = () => {
        if (release() && !stopped) reconnectTimer = setTimeout(connect, 2000);
      };
      socket.onerror = () => connection.close();
    }

    async function start(): Promise<void> {
      try {
        await waitForOwnerAuthBootstrap();
      } catch {
        return;
      }
      if (stopped) return;
      if (!window.location.pathname.startsWith("/s/")) setWelcomeVisible(true);
      // Desktop, Web, and Mobile show the cached active list until the server responds.
      const kept = cachedSessionList<never>();
      if (kept && Object.keys(useSessionStore.getState().conversations).length === 0) {
        handleSessionsList(kept, { from_cache: true });
      } else if (!kept) {
        void restoreCachedSessionList<never>().then((rows) => {
          if (
            !stopped
            && rows
            && Object.keys(useSessionStore.getState().conversations).length === 0
            && !useSessionStore.getState().sessionsListed
          ) {
            handleSessionsList(rows, { from_cache: true });
          }
        });
      }
      connect();
    }
    start();

    const keepalive = setInterval(() => {
      if (owns(socket) && socket.readyState === WebSocket.OPEN) socket.send("ping");
    }, 30000);

    // A phone suspends the page in the background and the socket dies
    // without a close, so coming back would wait for the next keepalive.
    // On return (and when the app finds another address) a socket that is
    // not open reconnects at once, and an open one must answer a ping
    // within `probeWait` or is closed and replaced.
    // A dead connection's close can take a minute to report: its close
    // handling runs now, and the next socket opens at once.
    const drop = (dead: WebSocket) => {
      if (!owns(dead) || !releaseConnection?.()) return;
      // A native close may be delayed. Notify other listeners now, unless
      // the transport already did so synchronously.
      let notified = false;
      dead.addEventListener("close", () => { notified = true; }, { once: true });
      try { dead.close(); } catch { /* already closed */ }
      if (!notified) dead.dispatchEvent(new CloseEvent("close"));
      connect();
    };
    // The operating system reports a dead peer on this computer as a close,
    // so silence there means a busy worker, not a dead link.
    const probeWait = () => !mobileBridge() && isLoopbackHost(location.hostname) ? 25_000 : 2000;
    let probe: { socket: WebSocket; sent: number } | undefined;
    const wake = () => {
      if (stopped || document.visibilityState === "hidden") return;
      const mobile = mobileBridge();
      const moved = !!(mobile && socket && socket.url !== mobile.socket.url);
      if (!socket || socket.readyState === WebSocket.CLOSED || socket.readyState === WebSocket.CLOSING) {
        if (socket && !releaseConnection?.()) return;
        if (reconnectTimer) clearTimeout(reconnectTimer);
        reconnectTimer = null;
        connect();
        return;
      }
      if (socket.readyState !== WebSocket.OPEN && !moved) return;
      const probed = socket;
      if (moved) {
        drop(probed);
        return;
      }
      const sent = Date.now();
      try { probed.send("ping"); } catch { /* closing already */ }
      const wait = probeWait();
      // The long wait keeps its first deadline: returning again within it
      // would otherwise postpone the replacement of a silent socket each time.
      if (wait > 2000 && probe?.socket === probed && heardAt < probe.sent) return;
      probe = { socket: probed, sent };
      clearTimeout(wakeCheck);
      wakeCheck = setTimeout(() => {
        if (socket === probed && heardAt < sent) drop(probed);
      }, wait);
    };
    document.addEventListener?.("visibilitychange", wake);
    window.addEventListener?.("online", wake);
    window.addEventListener?.("openprogram-mobile-address", wake);
    window.addEventListener?.("op:ws-reconnect-now", wake);
    window.addEventListener?.("pagehide", returnSendsOnPageHide);

    return dispose;

    function dispose() {
      if (stopped) return;
      stopped = true;
      if (disposeOwner === dispose) disposeOwner = undefined;
      stopLanguage();
      connectionAbort?.abort();
      if (reconnectTimer) clearTimeout(reconnectTimer);
      clearInterval(keepalive);
      document.removeEventListener?.("visibilitychange", wake);
      window.removeEventListener?.("online", wake);
      window.removeEventListener?.("openprogram-mobile-address", wake);
      window.removeEventListener?.("op:ws-reconnect-now", wake);
      window.removeEventListener?.("pagehide", returnSendsOnPageHide);
      const connection = socket;
      releaseConnection?.();
      connection?.close();
    }

  }, []);
}
