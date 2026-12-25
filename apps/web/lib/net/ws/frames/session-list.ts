import { noteOpened } from "@/lib/runtime-bridge/session/opened-conversation";
import { useAppActivity } from "@/lib/chat/run/app-activity";
import { hasPendingFirstAck, hasPendingUserText } from "@/lib/chat/send/pending-user-text";
import { hasUnansweredSend } from "@/lib/chat/send/returned-sends";
import { confirmSessionDeletion } from "@/lib/chat/session-deletion";
import { showToast } from "@/lib/format-utils/toast";
import { translateText } from "@/lib/i18n";
import { cacheSessionList } from "@/lib/mobile/session-list-cache";
import { markListArrived } from "@/lib/net/startup-ready";
import { noteListStamp, requestFirstPage } from "@/lib/net/ws/session-list-requests";
import { getSocket } from "@/lib/net/ws/socket";
import {
  clearChannelRollback,
  confirmChannelRollback,
  consumeChannelRollback,
} from "@/lib/runtime-bridge/actions/draft-channel-choice";
import { applyConversationChannelState } from "@/lib/runtime-bridge/session/conversations";
import { requestSessionLoad } from "@/lib/runtime-bridge/session/session-load";
import { useSessionStore, type ConvSummary } from "@/lib/session-store";
import type { ConversationCounts } from "@/lib/session-store/types";
import { conversationSummary } from "@/lib/session-store/conversation-summary";
import { recentConversations } from "@/lib/session-store/conversation-views";
import { chatAckIsActive, isDraftSession, useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { visibleSessionIds } from "@/lib/tabs/navigation/shell-session";
import type { FrameConnection, FrameHandlers } from "./frame";

interface SessionRow {
  id: string;
  title?: string;
  created_at?: number;
  /** 最后活跃时间（服务端每次列表都带上，权威值总是覆盖）。 */
  updated_at?: number;
  /** Sidebar placement in the project list (see sessions-list helpers). */
  sort_at?: number;
  sort_since?: number;
  channel?: string | null;
  harness?: string | null;
  model?: string | null;
  account_id?: string | null;
  peer?: string | null;
  peer_display?: string | null;
  source?: string | null;
  /** The outside agent it was brought in from. */
  origin?: string | null;
  agent_id?: string | null;
  preview?: string | null;
  pinned?: boolean;
  archived?: boolean;
  group?: string | null;
  /** Lifecycle status for the sidebar's leading dot (Claude-Code-style):
   *  "needs_input" → amber, "done" → completed, "failed" → the last turn
   *  failed; "done"/"failed" pair with `unread` for the blue/red dot. */
  status?: "needs_input" | "done" | "failed" | "running" | "idle" | null;
  /** Finished result not yet opened → blue dot. */
  unread?: boolean;
  /** Project NAME this conversation belongs to (home-folder name for
   *  ad-hoc chats) — drives the sidebar's "group by project" view. */
  project?: string | null;
  /** That project's id; none or an unknown one is the home project. */
  project_id?: string | null;
  machine_id?: string | null;
  /** Sent only for a conversation that could not be brought into the present form: why. */
  not_converted?: string | null;
}

/** A conversation the user is looking at never shows the unread dot: its
 *  own finished turn is already seen. The focused one (the route) is also
 *  marked read on the server, which keeps that socket's focus on it; a
 *  split's other pane is cleared here only, so focus stays put. */
function unreadOnScreen(sessionId: string): boolean {
  if (typeof document !== "undefined" && document.visibilityState === "hidden") return false;
  if (!visibleSessionIds(useCenterTabs.getState()).includes(sessionId)) return false;
  if (sessionId === useSessionStore.getState().currentSessionId
      && typeof window !== "undefined" && window.location.pathname === "/s/" + sessionId) {
    const sock = getSocket();
    if (sock && sock.readyState === WebSocket.OPEN) {
      sock.send(JSON.stringify({ action: "mark_session_read", session_id: sessionId }));
    }
  }
  return true;
}

export interface SessionsListMeta {
  append?: boolean;
  has_more?: boolean;
  next_cursor?: number | null;
  counts?: ConversationCounts;
  include_archived?: boolean;
  project_id?: string | null;
  /** Beside page 1, when the server could tell what changed since the last one:
   *  the other rows that changed, and the ids of deleted conversations. */
  changed?: SessionRow[];
  removed?: string[];
  from_cache?: boolean;
}

/** The one place that takes a row of the server: it is whole, and stands in the
 *  place of the one held. Two things only this page knows: how the files stand to
 *  the branch, and that the conversation is on screen. */
function takeRow(row: SessionRow): ConvSummary {
  return conversationSummary({
    ...row,
    workspace_alignment: useSessionStore.getState().conversations[row.id]?.workspace_alignment,
    unread: !!row.unread && !unreadOnScreen(row.id),
  });
}

/** The first send of a New chat lost its answer, and now the server lists the
 *  conversation: the chat is no draft any more, and a read says whether it
 *  holds the message. */
function readListedDraft(sid: string): void {
  if (!useSessionStore.getState().conversations[sid] || !isDraftSession(sid) || !hasUnansweredSend(sid)
    || hasPendingUserText(sid)) return;
  const shown = chatAckIsActive(sid);
  useCenterTabs.getState().markSessionReady(sid);
  if (!shown) return;
  noteOpened(sid);
  useSessionStore.getState().setCurrentConv(sid);
  if (window.location.pathname === "/chat") history.replaceState(null, "", "/s/" + sid);
  requestSessionLoad({ action: "load_session", session_id: sid });
}

function keepListForNextStart(): void {
  cacheSessionList(() => recentConversations(useSessionStore.getState().conversations));
}

export function handleSessionsList(data: SessionRow[], meta?: SessionsListMeta): void {
  const rows = Array.isArray(data) ? data : [];
  const held = useSessionStore.getState().conversations;

  if (meta?.append) {
    const listMeta = {
      loadingMoreSessions: false,
      counts: meta.counts,
      ...(meta.project_id
        ? {
            projectPage: {
              projectId: meta.project_id,
              hasMore: !!meta.has_more,
              nextCursor: meta.next_cursor ?? null,
            },
          }
        : {
            hasMoreSessions: !!meta.has_more,
            nextSessionsCursor: meta.next_cursor ?? null,
          }),
    };
    useSessionStore.getState().mergeConversations(
      rows.filter((c) => c?.id).map(takeRow),
      listMeta,
    );
    keepListForNextStart();
    return;
  }

  const sid = useSessionStore.getState().currentSessionId;
  // The rows take the place of all that is held but private chats, which no list names, and the open one. Beside what
  // changed since the last list, the other rows of this computer stay; a linked one's are read again.
  const kept = Object.values(held).filter((conv) =>
    conv.private || conv.id === sid || (meta?.removed && !conv.machine_id));
  const convs = new Map(kept.map((conv) => [conv.id, conv]));
  const listed = [...(meta?.changed ?? []), ...rows].filter((c) => c?.id);
  for (const c of listed) convs.set(c.id, takeRow(c));

  if (!meta?.from_cache) {
    const archivedLoaded = meta?.include_archived !== undefined ? !!meta.include_archived : true;
    useSessionStore.getState().setConversations([...convs.values()], {
      counts: meta?.counts,
      archivedLoaded,
      hasMoreSessions: !!meta?.has_more,
      nextSessionsCursor: meta?.next_cursor ?? null,
      loadingMoreSessions: false,
    });
    markListArrived(sid ?? null);
    keepListForNextStart();
    for (const c of listed) readListedDraft(c.id);
  } else {
    useSessionStore.getState().setConversations([...convs.values()]);
  }
}

function reconcileSessionStatusWithRunningTask(
  sessionId: string,
  status: SessionRow["status"] | undefined,
): void {
  if (!sessionId || !status) return;
  const store = useSessionStore.getState();
  const hasTask = Boolean(store.runningTasks[sessionId]);
  if (status === "running" && !hasTask) {
    queueMicrotask(() => {
      if (useSessionStore.getState().runningTasks[sessionId]) return;
      const sock = getSocket();
      if (sock && sock.readyState === WebSocket.OPEN) {
        sock.send(JSON.stringify({ action: "get_run_state", session_id: sessionId }));
      }
    });
    return;
  }
  if ((status === "done" || status === "failed" || status === "idle") && hasTask) {
    queueMicrotask(() => {
      const current = useSessionStore.getState().runningTasks[sessionId];
      if (!current || hasPendingFirstAck(sessionId) || hasPendingUserText(sessionId)) return;
      const sock = getSocket();
      if (sock && sock.readyState === WebSocket.OPEN) {
        sock.send(JSON.stringify({ action: "get_run_state", session_id: sessionId }));
      }
    });
  }
}

/** What became of an archive change in the app the conversation belongs to. */
export function handleArchiveSyncState(
  data: { session_id?: string; desired?: boolean; status?: string } | null,
): void {
  const sid = data?.session_id;
  if (!sid) return;
  if (data.status === "deferred") {
    const msg = data.desired === false
      ? translateText(
          "Unarchived locally; will sync once the external app is idle or running.",
          "已在本地取消归档，外部应用空闲或启动后将自动同步。",
        )
      : translateText(
          "Archived locally; will sync once the external app is idle or running.",
          "已在本地归档，外部应用空闲或启动后将自动同步。",
        );
    showToast(msg, { tone: "info", sessionId: sid, key: `archive-sync:${sid}` });
  } else if (data.status === "failed") {
    showToast(
      translateText(
        "Updated locally, but syncing archive state to the external app failed.",
        "已在本地更新，但同步外部应用归档状态失败。",
      ),
      { tone: "warn", sessionId: sid, key: `archive-sync:${sid}` },
    );
  }
}

/** A conversation's row as it is now, the moment it changed. */
export function handleSessionUpdated(row: SessionRow | null): void {
  if (!row?.id) return;
  useSessionStore.getState().upsertConversation(takeRow(row));
  keepListForNextStart();
  reconcileSessionStatusWithRunningTask(row.id, row.status);
  readListedDraft(row.id);
}

/** The server has the conversation no longer. In the window that asked for it, this can come before the answer; in
 *  the others it is the only word. */
function conversationDeleted(sid: string, connection: FrameConnection): void {
  if (!connection.current() || confirmSessionDeletion(sid, connection.socket)) return;
  void import("@/lib/tabs/navigation/open-session").then(({ forgetDeletedSession }) => {
    if (connection.current()) forgetDeletedSession(sid);
  });
}

let projectsChangedQueued = false;

export const sessionListFrames: FrameHandlers = {
  sessions_list: (msg, connection) => {
    const d = msg.data;
    const envelope = msg as Omit<SessionsListMeta, "from_cache"> & { broadcast?: boolean; stamp?: string };
    // Much changed at once. The page sent with it does not name all of it.
    if (envelope.broadcast) {
      requestFirstPage(connection);
      return;
    }
    if (envelope.stamp) noteListStamp(envelope.stamp);
    handleSessionsList((d ?? []) as never, {
      append: envelope.append,
      has_more: envelope.has_more,
      next_cursor: envelope.next_cursor,
      counts: envelope.counts,
      include_archived: envelope.include_archived,
      project_id: envelope.project_id,
      changed: envelope.changed,
      removed: envelope.removed,
    });
    for (const sid of envelope.removed ?? []) conversationDeleted(sid, connection);
    if (Array.isArray(d)) {
      if (envelope.append || envelope.project_id) useAppActivity.getState().merge(d);
      else useAppActivity.getState().seed(d);
    }
  },
  session_updated: ({ data: d }) => {
    handleSessionUpdated((d ?? null) as never);
  },
  session_counts: ({ data: d }) => {
    useSessionStore.getState().setSessionsListMeta({ counts: d as unknown as ConversationCounts });
  },
  archive_sync_state: ({ data: d }) => {
    handleArchiveSyncState((d ?? null) as never);
  },
  session_deleted: (msg, connection) => {
    const sid = (msg as { session_id?: string }).session_id;
    if (sid) conversationDeleted(sid, connection);
  },
  session_channel_updated: ({ data: d }) => {
    const sid = d?.session_id as string | undefined;
    if (d?.ok) {
      if (sid) {
        const nextChannel = (d.channel as string) || null;
        const nextState = {
          channel: nextChannel,
          account_id: nextChannel ? ((d.account_id as string) || "default") : null,
          peer: nextChannel ? ((d.peer as string) || null) : null,
          peer_display: nextChannel ? ((d.peer_display as string) || null) : null,
        };
        const isExternalEviction = Boolean((d as { evicted_by?: unknown }).evicted_by);
        if (isExternalEviction) {
          clearChannelRollback(sid);
          applyConversationChannelState(sid, nextState, { refresh: true });
        } else if (confirmChannelRollback(sid, nextState) !== false) {
          applyConversationChannelState(sid, nextState, { refresh: true });
        }
      }
    } else {
      const rollback = sid ? consumeChannelRollback(sid) : null;
      if (sid && rollback) {
        applyConversationChannelState(sid, rollback, { refresh: true });
      }
      const err = typeof d?.error === "string" && d.error.trim()
        ? d.error
        : translateText("Failed to update channel binding.", "无法更新频道绑定。");
      showToast(err, { tone: "error", sessionId: sid });
    }
  },
  projects_changed: (_msg, connection) => {
    if (!projectsChangedQueued) {
      projectsChangedQueued = true;
      queueMicrotask(() => {
        projectsChangedQueued = false;
        if (connection.current()) window.dispatchEvent(new Event("project-changed"));
      });
    }
  },
};
