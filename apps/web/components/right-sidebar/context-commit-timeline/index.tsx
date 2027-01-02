"use client";

/**
 * Requests timeline — right-dock "Context" view.
 *
 * Lists the requests the model was sent in this session, one per round
 * (newest first). Clicking a row expands its items so the user can see
 * what the LLM was given then (rendered text + per-item state). Requests
 * behind the same DAG fork point collapse into a single row with a
 * switcher (CommitGroupRow). Item list is paginated (ItemList).
 *
 * Talks to the backend via the shared app socket (`getSocket()`):
 *   send  → {action:"list_context_commits", session_id}
 *           {action:"get_context_commit_detail", session_id, commit_id}
 *   recv  → {type:"context_commits_list",  data:{session_id, commits}}
 *           {type:"context_commit_detail", data:{id, items, ...}}
 *
 * Local state only — no zustand slice. We piggyback on the raw
 * MessageEvent stream alongside the existing window-bridge dispatcher.
 *
 * Each conversation's list and every commit's items are kept for the life
 * of the window: coming back draws them at once and the list is asked for
 * again behind them. A list reply that carries an error leaves what is
 * shown and is asked for again, without a word, waiting 1 s and doubling
 * up to 30 s. A commit whose items do not arrive is asked for again the same
 * way while its row is open; a reply that says it has none (not found, a
 * refused read) is final and the row simply shows no items.
 */

import { memo, useCallback, useEffect, useRef, useState } from "react";
import { useTranslation } from "@/lib/i18n";
import { useSessionStore } from "@/lib/session-store";
import { getSocket } from "@/lib/net/ws/socket";

import { CommitGroupRow } from "./rows/commit-group-row";
import type { CommitDetail, CommitMeta } from "./types";
import { groupCommits, wsSend } from "./utils";
import { detailReplyOutcome, retryDelay } from "./retry";
import { activateOnKey } from "@/lib/utils";
import { useRailPanelActivity } from "../use-deferred-rail-active";

/** The last list read of each conversation, and every commit's items. */
const keptCommits = new Map<string, CommitMeta[]>();
const keptDetails = new Map<string, CommitDetail>();
/** The start of a `context_commits_list` or `context_commit_detail` frame. */
const COMMIT_FRAME_HEAD = /^\{\s*"type"\s*:\s*"context_commit/;
/** Commits the server answered it has no items for; not asked again. */
const refusedDetails = new Set<string>();

export const ContextCommitTimeline = memo(function ContextCommitTimeline({
  active,
}: {
  active?: boolean;
} = {}) {
  const { text } = useTranslation();
  const dockVisible = useSessionStore((s) =>
    active !== undefined ? false : s.rightDock.open && s.rightDock.view === "context",
  );
  const isContextVisible = active !== undefined ? active : dockVisible;
  const { live, keepRendered } = useRailPanelActivity(isContextVisible);
  const sessionId = useSessionStore((s) => (isContextVisible || keepRendered ? s.currentSessionId : null));
  // Subscribe so this component re-runs the auto-refresh effect both
  // when the active turn completes (runningTask falls from set → null)
  // and when the user reveals the Context tab, while staying completely
  // idle whenever Context is hidden.
  const runningTask = useSessionStore((s) =>
    keepRendered && sessionId ? s.runningTasks[sessionId] : null,
  );
  const [commits, setCommits] = useState<CommitMeta[]>(() => (sessionId && keptCommits.get(sessionId)) || []);
  // Whose list has been read: until then an empty list says nothing.
  const [readSession, setReadSession] = useState<string | null>(() => sessionId && keptCommits.has(sessionId) ? sessionId : null);
  const [expanded, setExpanded] = useState<string | null>(null);
  const [details, setDetails] = useState<Record<string, CommitDetail>>(() => Object.fromEntries(keptDetails));
  const [refused, setRefused] = useState<ReadonlySet<string>>(() => new Set(refusedDetails));
  const [loading, setLoading] = useState(false);

  // Ref mirror of sessionId so the long-lived onMsg listener always
  // sees the latest value, not the one captured when the effect first
  // ran. See the listener block below.
  const sessionIdRef = useRef(sessionId);
  useEffect(() => { sessionIdRef.current = sessionId; }, [sessionId]);
  // Another conversation draws what was last read of it.
  const shownSession = useRef(sessionId);
  useEffect(() => {
    if (shownSession.current === sessionId) return;
    shownSession.current = sessionId;
    setCommits((sessionId && keptCommits.get(sessionId)) || []);
    setReadSession(sessionId && keptCommits.has(sessionId) ? sessionId : null);
    setExpanded(null);
  }, [sessionId]);

  const refresh = useCallback(() => {
    if (!sessionId) {
      setCommits([]);
      return;
    }
    setLoading(true);
    wsSend({ action: "list_context_commits", session_id: sessionId });
  }, [sessionId]);
  const refreshRef = useRef(refresh);
  useEffect(() => { refreshRef.current = refresh; }, [refresh]);

  // Listen to ws messages on the current socket only while the Context view
  // is active/fading so inactive tabs never inspect every WS frame in the app.
  const wsStatus = useSessionStore((s) => (keepRendered ? s.wsStatus : "closed"));
  const listRetry = useRef(0);
  const listFailures = useRef(0);
  useEffect(() => () => window.clearTimeout(listRetry.current), []);
  useEffect(() => { listFailures.current = 0; }, [sessionId]);
  const onMsg = useCallback((ev: MessageEvent) => {
    // Every frame on the socket passes here, whole transcript reads among
    // them: only a frame whose type names a context commit is parsed.
    if (typeof ev.data !== "string" || !COMMIT_FRAME_HEAD.test(ev.data.slice(0, 64))) return;
    let msg: { type?: string; data?: Record<string, unknown> } | null = null;
    try {
      msg = JSON.parse(ev.data);
    } catch {
      return;
    }
    if (!msg) return;
    if (msg.type === "context_commits_list") {
      const d = msg.data as { session_id?: string; commits?: CommitMeta[]; error?: unknown };
      // Drop late responses from a previous session.
      const session = sessionIdRef.current;
      if (!session || (d.session_id && d.session_id !== session)) return;
      setLoading(false);
      if (d.error || !Array.isArray(d.commits)) {
        // The list on screen stays; it is asked for again in a moment.
        console.warn("Context: could not read the commits", d.error);
        if (!listRetry.current) {
          const wait = retryDelay(listFailures.current++);
          listRetry.current = window.setTimeout(() => { listRetry.current = 0; refreshRef.current(); }, wait);
        }
        return;
      }
      listFailures.current = 0;
      keptCommits.set(session, d.commits);
      setCommits(d.commits);
      setReadSession(session);
    } else if (msg.type === "context_commit_detail") {
      const d = msg.data as unknown as CommitDetail;
      if (!d || !d.id) return;
      // The server's answer that a commit has no items is final.
      if (detailReplyOutcome(d) === "refused") {
        console.warn("Context: no items for a commit", d.id, d.error);
        refusedDetails.add(d.id);
        setRefused(new Set(refusedDetails));
        return;
      }
      keptDetails.set(d.id, d);
      setDetails((prev) => ({ ...prev, [d.id]: d }));
    }
  }, []);
  useEffect(() => {
    if (!keepRendered) return;
    const sock = getSocket();
    if (!sock) return;
    sock.addEventListener("message", onMsg);
    return () => sock.removeEventListener("message", onMsg);
  }, [onMsg, wsStatus, keepRendered]);

  // An open row whose items have not come back asks again, waiting 1 s and
  // doubling up to 30 s, until the items or the server's final answer arrive.
  const expandedAnswered = expanded ? Boolean(details[expanded]) || refused.has(expanded) : true;
  useEffect(() => {
    if (!live) return;
    if (!expanded || expandedAnswered) return;
    const id = expanded;
    let failures = 0;
    let timer = 0;
    const askLater = () => {
      timer = window.setTimeout(() => {
        wsSend({ action: "get_context_commit_detail", session_id: sessionId, commit_id: id });
        askLater();
      }, retryDelay(failures++));
    };
    askLater();
    return () => window.clearTimeout(timer);
  }, [expanded, expandedAnswered, sessionId, live]);

  // Auto-refresh. Fires on any of:
  //   - session change (currentSessionId)
  //   - turn finishes  (runningTask falls from set → null)
  //   - user reveals Context tab (after rail-open motion settles)
  //   - the socket opens (mount can race socket-open; a reconnect)
  // Only the dock-visibility branch is short-circuited when the tab is
  // hidden — there's no point hitting the server if the user can't see
  // the result. The other branches still arm so opening the tab later
  // shows up-to-date data.
  // runningTask is the dependency, but we read its presence as a bool —
  // null means "no turn running" which is what we care about; the
  // ref-equality on the same object would skip the refresh otherwise.
  const turnIdle = runningTask == null;
  const socketOpen = wsStatus === "open";
  useEffect(() => {
    if (!sessionId) return;
    if (!live) return;
    if (!turnIdle) return;
    const sock = getSocket();
    if (socketOpen && sock && sock.readyState === WebSocket.OPEN) refresh();
  }, [refresh, sessionId, live, turnIdle, socketOpen]);

  function toggleRow(id: string) {
    if (expanded === id) {
      setExpanded(null);
      return;
    }
    setExpanded(id);
    if (!details[id] && !refused.has(id)) {
      wsSend({ action: "get_context_commit_detail", session_id: sessionId, commit_id: id });
    }
  }

  // Three-phase Refresh hint: idle ("Refresh") → loading ("…") →
  // done ("Done!" green for 2s) → idle. Timer parked in a ref so
  // dependency churn can't cancel the revert.
  const [phase, setPhase] = useState<"idle" | "loading" | "done">("idle");
  const prevLoadingRef = useRef(loading);
  const doneTimerRef = useRef<number>(0);
  useEffect(() => {
    if (prevLoadingRef.current && !loading && phase === "loading") {
      setPhase("done");
      if (doneTimerRef.current) window.clearTimeout(doneTimerRef.current);
      doneTimerRef.current = window.setTimeout(() => setPhase("idle"), 2000);
    }
    prevLoadingRef.current = loading;
  }, [loading, phase]);
  function onRefreshClick() {
    if (!sessionId) return;
    setPhase("loading");
    refresh();
  }

  return (
    <div
      style={{
        flex: 1,
        minHeight: 0,
        display: "flex",
        flexDirection: "column",
        fontSize: "var(--right-panel-text-size, var(--fs-sm))",
        color: "var(--text-bright)",
      }}
    >
      <div
        className="sidebar-section-header"
        style={{ cursor: "default", marginTop: 16 }}
      >
        <span className="sidebar-section-title">
          {text("Context", "上下文")}{commits.length ? ` (${commits.length})` : ""}
        </span>
        <span
          className="sidebar-section-hint"
          style={{
            cursor: sessionId ? "pointer" : "not-allowed",
            opacity: phase !== "idle" ? 0.85 : undefined,
            color: phase === "done" ? "var(--commit-refresh-done)" : undefined,
          }}
          onClick={onRefreshClick}
          role="button"
          tabIndex={0}
          onKeyDown={activateOnKey(onRefreshClick)}
        >
          {phase === "loading" ? "…" : phase === "done" ? text("Done!", "已完成") : text("Refresh", "刷新")}
        </span>
      </div>
      <div style={{ flex: 1, overflowY: "auto", contain: "layout style" }}>
        {!sessionId && (
          <div style={{ padding: 14, color: "var(--text-muted)" }}>
            {text("No active session.", "当前没有活动对话。")}
          </div>
        )}
        {sessionId && readSession === sessionId && commits.length === 0 && (
          <div style={{ padding: 14, color: "var(--text-muted)" }}>
            {text("No model requests yet.", "还没有发给模型的请求。")}
          </div>
        )}
        {groupCommits(commits).map((g) => (
          <CommitGroupRow
            key={g.id}
            attempts={g.attempts}
            expandedId={expanded}
            details={details}
            onToggle={toggleRow}
          />
        ))}
      </div>
    </div>
  );
});
