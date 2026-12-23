import { noteOpened } from "@/lib/runtime-bridge/session/opened-conversation";
import { useAppActivity } from "@/lib/chat/run/app-activity";
import { hasPendingFirstAck, hasPendingUserText } from "@/lib/chat/send/pending-user-text";
import { hasUnansweredSend } from "@/lib/chat/send/returned-sends";
import { forgetQueuedSends } from "@/lib/chat/send/send-queue";
import { confirmSessionDeletion } from "@/lib/chat/session-deletion";
import { showToast } from "@/lib/format-utils/toast";
import { translateText } from "@/lib/i18n";
import { cacheSessionList } from "@/lib/mobile/session-list-cache";
import { markListArrived } from "@/lib/net/startup-ready";
import { getSocket } from "@/lib/net/ws/socket";
import {
  clearChannelRollback,
  confirmChannelRollback,
  consumeChannelRollback,
  draftChannelChoiceHost,
  dropDraftChannelChoice,
} from "@/lib/runtime-bridge/actions/draft-channel-choice";
import { applyConversationChannelState, newSession } from "@/lib/runtime-bridge/session/conversations";
import { requestSessionLoad } from "@/lib/runtime-bridge/session/session-load";
import { useSessionStore, type ConvSummary } from "@/lib/session-store";
import { conversationSummary } from "@/lib/session-store/conversation-summary";
import { recentConversations } from "@/lib/session-store/conversation-views";
import { chatAckIsActive, isDraftSession, useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { visibleSessionIds } from "@/lib/tabs/navigation/shell-session";
import type { FrameHandlers } from "./frame";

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
  archived_count?: number;
  total_active?: number;
  include_archived?: boolean;
  project_id?: string | null;
  from_cache?: boolean;
}

function mergedRow(held: ConvSummary | undefined, c: SessionRow): ConvSummary {
  if (!held) return conversationSummary({ ...c, unread: !!c.unread && !unreadOnScreen(c.id) });
  const existing: Record<string, unknown> = { ...held };
  if (c.created_at && (!existing.created_at || existing.created_at === 0)) {
    existing.created_at = c.created_at;
  }
  if ("channel" in c) existing.channel = c.channel || null;
  if ("account_id" in c) existing.account_id = c.account_id || null;
  // The agent it runs in changes with its Harness chip: always current.
  existing.harness = c.harness || null;
  existing.model = c.model || null;
  if (c.peer !== undefined) existing.peer = c.peer || null;
  if (c.peer_display !== undefined) existing.peer_display = c.peer_display || null;
  if (c.source !== undefined) existing.source = c.source || null;
  if (c.origin !== undefined) existing.origin = c.origin || null;
  if (c.preview !== undefined) existing.preview = c.preview || null;
  // Conversation-management flags are authoritative from the
  // server on every list — always overwrite (unlike title/preview
  // which we only backfill) so a pin/archive/group change made in
  // another tab propagates here on the next list.
  if (c.pinned !== undefined) existing.pinned = !!c.pinned;
  if (c.archived !== undefined) existing.archived = !!c.archived;
  if (c.group !== undefined) existing.group = c.group || "";
  if (c.status !== undefined) {
    existing.status = c.status || undefined;
  } else if (useSessionStore.getState().runningTasks[c.id]) {
    // Preserve live status across cold-cache / partial hydration when a turn runs.
    existing.status = existing.status || undefined;
  }
  if (c.unread !== undefined) existing.unread = !!c.unread && !unreadOnScreen(c.id);
  if (c.sort_at !== undefined) existing.sort_at = c.sort_at || 0;
  if (c.sort_since !== undefined) existing.sort_since = c.sort_since || 0;
  existing.not_converted = c.not_converted || undefined;
  if (c.project !== undefined) existing.project = c.project || "";
  if (c.machine_id !== undefined) existing.machine_id = c.machine_id || null;
  if (c.agent_id) existing.agent_id = c.agent_id;
  if (c.created_at != null && existing.created_at == null) {
    existing.created_at = c.created_at;
  }
  if (c.updated_at != null) existing.updated_at = c.updated_at;
  if (c.title && !existing.title) existing.title = c.title;
  return conversationSummary(existing);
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

/** 上一条 sessions_list 消息里的会话 id 集合（首条到达前为 null）。 */
let prevServerListedIds: Set<string> | null = null;

export function handleSessionsList(data: SessionRow[], meta?: SessionsListMeta): void {
  const rows = Array.isArray(data) ? data : [];
  const held = useSessionStore.getState().conversations;

  if (meta?.append) {
    const listMeta = {
      loadingMoreSessions: false,
      ...(typeof meta.archived_count === "number" ? { archivedCount: meta.archived_count } : {}),
      ...(typeof meta.total_active === "number" ? { totalActive: meta.total_active } : {}),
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
      rows.filter((c) => c?.id).map((c) => mergedRow(held[c.id], c)),
      listMeta,
    );
    keepListForNextStart();
    return;
  }

  const serverIds = new Set(rows.map((c) => c.id));
  const partialFirstPage = meta?.include_archived === false;
  const hasMore = !!meta?.has_more;
  const cursor = meta?.next_cursor ?? null;

  const kept = Object.values(held).filter((conv) => {
    if (serverIds.has(conv.id)) return true;
    if (!partialFirstPage) return false;
    // Keep hydrated archived rows and older active pages when receiving page 1.
    if (conv.archived || conv.id === useSessionStore.getState().currentSessionId) return true;
    return hasMore && cursor != null && (conv.updated_at || conv.created_at || 0) <= cursor;
  });
  const convs = new Map(kept.map((conv) => [conv.id, conv]));
  for (const c of rows) if (c?.id) convs.set(c.id, mergedRow(convs.get(c.id), c));

  if (!meta?.from_cache) {
    const archivedLoaded = meta?.include_archived !== undefined ? !!meta.include_archived : true;
    const archivedCount = typeof meta?.archived_count === "number"
      ? meta.archived_count
      : rows.filter((c) => !!c.archived).length;
    const totalActive = typeof meta?.total_active === "number"
      ? meta.total_active
      : [...convs.values()].filter((c) => !c.archived).length;
    useSessionStore.getState().setConversations([...convs.values()], {
      archivedCount,
      totalActive,
      archivedLoaded,
      hasMoreSessions: hasMore,
      nextSessionsCursor: cursor,
      loadingMoreSessions: false,
    });
    const sid = useSessionStore.getState().currentSessionId;
    markListArrived(sid ?? null);
    keepListForNextStart();
    for (const c of rows) if (c?.id) readListedDraft(c.id);

    if (sid && !convs.has(sid) && !hasMore && prevServerListedIds?.has(sid)) {
      newSession();
    }
    prevServerListedIds = serverIds;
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
/** Patch (or insert when full summary is provided) a single conversation
 *  from a ``session_updated`` frame so activity bumps and edits reflect
 *  immediately without a full re-list. */
export function handleSessionUpdated(
  data: (Partial<SessionRow> & {
    id?: string;
    external_archive_sync?: { desired?: boolean; status?: string; reason?: string } | null;
  }) | null,
): void {
  if (!data || !data.id) return;
  const syncState = data.external_archive_sync;
  if (syncState?.status === "deferred") {
    const msg = syncState.desired === false
      ? translateText(
          "Unarchived locally; will sync once the external app is idle or running.",
          "已在本地取消归档，外部应用空闲或启动后将自动同步。",
        )
      : translateText(
          "Archived locally; will sync once the external app is idle or running.",
          "已在本地归档，外部应用空闲或启动后将自动同步。",
        );
    showToast(msg, { tone: "info", sessionId: data.id, key: `archive-sync:${data.id}` });
  } else if (syncState?.status === "failed") {
    showToast(
      translateText(
        "Updated locally, but syncing archive state to the external app failed.",
        "已在本地更新，但同步外部应用归档状态失败。",
      ),
      { tone: "warn", sessionId: data.id, key: `archive-sync:${data.id}` },
    );
  }
  const held = useSessionStore.getState().conversations[data.id];
  if (!held) {
    // Allow full summary upserts (new session created, remote session bumped,
    // or deep-link hydration) to insert into the list without a full broadcast.
    if (typeof data.title !== "string" && data.created_at == null && data.updated_at == null) {
      return;
    }
    useSessionStore.getState().upsertConversation(conversationSummary({
      ...data,
      title: data.title || data.id,
      created_at: data.created_at ?? data.updated_at ?? 0,
      updated_at: data.updated_at ?? data.created_at ?? 0,
      unread: !!data.unread && !unreadOnScreen(data.id),
    }));
    keepListForNextStart();
    if ("status" in data) reconcileSessionStatusWithRunningTask(data.id, data.status);
    readListedDraft(data.id);
    return;
  }

  const existing: Record<string, unknown> = { ...held };
  const wasArchived = !!existing.archived;
  if (typeof data.title === "string") existing.title = data.title;
  if (data.pinned !== undefined) existing.pinned = !!data.pinned;
  if (data.archived !== undefined) existing.archived = !!data.archived;
  if (data.group !== undefined) existing.group = data.group || "";
  if (data.status !== undefined) existing.status = data.status || undefined;
  if (data.unread !== undefined) existing.unread = !!data.unread && !unreadOnScreen(data.id);
  if (data.sort_at !== undefined) existing.sort_at = data.sort_at || 0;
  if (data.sort_since !== undefined) existing.sort_since = data.sort_since || 0;
  if (typeof data.agent_id === "string") existing.agent_id = data.agent_id;
  if (data.created_at != null && (!existing.created_at || existing.created_at === 0)) {
    existing.created_at = data.created_at;
  }
  if (data.updated_at != null) existing.updated_at = data.updated_at;
  if (data.project !== undefined) existing.project = data.project || "";
  if (data.machine_id !== undefined) existing.machine_id = data.machine_id || null;
  if (data.harness !== undefined) existing.harness = data.harness || null;
  if (data.model !== undefined) existing.model = data.model || null;
  if (data.channel !== undefined) existing.channel = data.channel || null;
  if (data.account_id !== undefined) existing.account_id = data.account_id || null;
  if (data.peer !== undefined) existing.peer = data.peer || null;
  if (data.peer_display !== undefined) existing.peer_display = data.peer_display || null;
  if (data.source !== undefined) existing.source = data.source || null;
  if (data.origin !== undefined) existing.origin = data.origin || null;
  if (data.preview !== undefined) existing.preview = data.preview || null;

  if ("archived" in data && !!data.archived !== wasArchived) {
    const store = useSessionStore.getState();
    const delta = data.archived ? 1 : -1;
    store.setSessionsListMeta({ archivedCount: Math.max(0, store.archivedCount + delta) });
  }
  useSessionStore.getState().upsertConversation(conversationSummary(existing));
  keepListForNextStart();
  if ("status" in data) reconcileSessionStatusWithRunningTask(data.id, data.status);
  readListedDraft(data.id);
}

export function handleSessionsBatchUpdated(
  data: { ids?: string[]; patch?: Partial<SessionRow> } | null,
): void {
  if (!data || !Array.isArray(data.ids) || !data.ids.length || !data.patch) return;
  const ids = data.ids.map(String).filter(Boolean);
  const patch = data.patch;
  const store = useSessionStore.getState();
  let archivedDelta = 0;

  for (const id of ids) {
    const conv = store.conversations[id];
    if (conv && "archived" in patch && !!patch.archived !== !!conv.archived) archivedDelta += patch.archived ? 1 : -1;
  }
  const storePatch: Record<string, unknown> = {};
  if ("archived" in patch) storePatch.archived = !!patch.archived;
  if ("pinned" in patch) storePatch.pinned = !!patch.pinned;
  if ("unread" in patch) storePatch.unread = !!patch.unread;
  if ("group" in patch) storePatch.group = patch.group || "";
  store.batchPatchConversations(ids, storePatch);
  if (archivedDelta !== 0) {
    store.setSessionsListMeta({ archivedCount: Math.max(0, store.archivedCount + archivedDelta) });
  }
  keepListForNextStart();
}

export function handleSessionsBatchDeleted(
  data: { session_ids?: string[] } | null,
): void {
  if (!data || !Array.isArray(data.session_ids) || !data.session_ids.length) return;
  const ids = data.session_ids.map(String).filter(Boolean);
  const store = useSessionStore.getState();
  let archivedDelta = 0;
  for (const id of ids) {
    if (store.conversations[id]?.archived) archivedDelta -= 1;
  }
  // First: clearing their run state would send what is queued.
  forgetQueuedSends(ids);
  store.batchRemoveConversations(ids);
  if (archivedDelta !== 0) {
    store.setSessionsListMeta({ archivedCount: Math.max(0, store.archivedCount + archivedDelta) });
  }
  void import("@/lib/tabs/navigation/open-session").then(({ forgetSessionAndRefocus }) => {
    for (const id of ids) forgetSessionAndRefocus(id, { alreadyRemoved: true });
  });
  keepListForNextStart();
}

let projectsChangedQueued = false;

export const sessionListFrames: FrameHandlers = {
  sessions_list: (msg) => {
    const d = msg.data;
    const envelope = msg as {
      append?: boolean;
      has_more?: boolean;
      next_cursor?: number | null;
      archived_count?: number;
      total_active?: number;
      include_archived?: boolean;
      project_id?: string | null;
    };
    handleSessionsList((d ?? []) as never, {
      append: envelope.append,
      has_more: envelope.has_more,
      next_cursor: envelope.next_cursor,
      archived_count: envelope.archived_count,
      total_active: envelope.total_active,
      include_archived: envelope.include_archived,
      project_id: envelope.project_id,
    });
    if (Array.isArray(d)) {
      if (envelope.append || envelope.project_id) useAppActivity.getState().merge(d);
      else useAppActivity.getState().seed(d);
    }
  },
  session_updated: ({ data: d }) => {
    handleSessionUpdated((d ?? null) as never);
  },
  sessions_batch_updated: ({ data: d }) => {
    handleSessionsBatchUpdated((d ?? null) as never);
  },
  sessions_batch_deleted: ({ data: d }) => {
    const ids = Array.isArray((d as { session_ids?: unknown[] } | undefined)?.session_ids)
      ? ((d as { session_ids: unknown[] }).session_ids)
      : [];
    for (const rawId of ids) {
      if (typeof rawId === "string" && rawId) {
        clearChannelRollback(rawId);
        dropDraftChannelChoice(draftChannelChoiceHost, rawId, false);
      }
    }
    handleSessionsBatchDeleted((d ?? null) as never);
  },
  session_deleted: (msg, connection) => {
    // The broadcast can beat the direct reply, including on the
    // requesting socket. In other windows it is the only confirmation.
    const sid = (msg as { session_id?: string }).session_id;
    if (typeof sid === "string" && sid && connection.current() && !confirmSessionDeletion(sid, connection.socket)) {
      void import("@/lib/tabs/navigation/open-session").then(({ forgetDeletedSession }) => {
        if (!connection.current()) return;
        forgetDeletedSession(sid);
      });
    }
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
        : "Failed to update channel binding.";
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
