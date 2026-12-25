import { HISTORY_PROTOCOL } from "@/lib/chat/history/session-history";
import { getSocket } from "@/lib/net/ws/socket";
import { useSessionStore } from "@/lib/session-store";

/** What the page asks or tells the Worker about its conversation list. */

/** The fields of a row the page reads (`frames/session-list.ts`, `app-activity.ts`); the Worker sends no other. */
export const SESSION_LIST_FIELDS = [
  "id", "title", "created_at", "updated_at", "sort_at", "sort_since", "channel", "harness", "model", "account_id",
  "peer", "peer_display", "source", "origin", "agent_id", "preview", "pinned", "archived", "group", "status", "unread",
  "project", "project_id", "machine_id", "not_converted", "app_activity",
] as const;

/** Up to where the last page 1 told what changed in the list; empty before the first. In memory only: the rows kept
 *  for the next start are replaced by its first answer. */
let listStamp = "";
export function noteListStamp(stamp: string): void {
  listStamp = stamp;
}

/** Asks for page 1, and for what else changed since the last one: on each connection, and when the Worker says that
 *  much changed. */
export function requestFirstPage(connection: { send(request: Record<string, unknown>): void }): void {
  connection.send({
    action: "list_sessions",
    history_version: HISTORY_PROTOCOL,
    fields: SESSION_LIST_FIELDS,
    include_archived: false,
    limit: 150,
    since: listStamp,
  });
}

/** Request the next page of sessions (Telegram-style cursor pagination) or load archived rows on demand. */
export function requestMoreSessions(opts?: {
  includeArchived?: boolean;
  projectId?: string;
  limit?: number;
}): boolean {
  const sock = getSocket();
  if (!sock || sock.readyState !== WebSocket.OPEN) return false;
  const store = useSessionStore.getState();
  if (opts?.includeArchived) {
    store.setSessionsListMeta({ loadingMoreSessions: true });
    sock.send(JSON.stringify({
      action: "list_sessions",
      history_version: 3,
      fields: SESSION_LIST_FIELDS,
      include_archived: true,
    }));
    return true;
  }
  if (opts?.projectId) {
    const projectPage = store.loadedProjects[opts.projectId];
    const beforeTs = projectPage ? projectPage.nextCursor : store.nextSessionsCursor;
    const excludeIds = beforeTs == null
      ? []
      : Object.values(store.conversations)
          .filter((c) => (c.updated_at || c.created_at || 0) <= beforeTs)
          .map((c) => c.id);
    store.setSessionsListMeta({ loadingMoreSessions: true });
    sock.send(JSON.stringify({
      action: "list_sessions",
      history_version: 3,
      fields: SESSION_LIST_FIELDS,
      include_archived: store.archivedLoaded,
      project_id: opts.projectId,
      limit: opts.limit ?? 50,
      ...(beforeTs != null ? { before_ts: beforeTs, exclude_ids: excludeIds } : {}),
    }));
    return true;
  }
  if (!store.hasMoreSessions || store.nextSessionsCursor == null || store.loadingMoreSessions) {
    return false;
  }
  const beforeTs = store.nextSessionsCursor;
  const excludeIds = Object.values(store.conversations)
    .filter((c) => !c.archived && (c.updated_at || c.created_at || 0) <= beforeTs)
    .map((c) => c.id);
  store.setSessionsListMeta({ loadingMoreSessions: true });
  sock.send(JSON.stringify({
    action: "list_sessions",
    history_version: 3,
    fields: SESSION_LIST_FIELDS,
    include_archived: store.archivedLoaded,
    limit: opts?.limit ?? 100,
    before_ts: beforeTs,
    exclude_ids: excludeIds,
  }));
  return true;
}

/** Opening a conversation clears its dot at once, before the server's
 *  session_updated echo of mark_session_read. */
export function markSessionReadLocally(sessionId: string): void {
  const summary = useSessionStore.getState().conversations[sessionId];
  if (summary?.unread) useSessionStore.getState().upsertConversation({ ...summary, unread: false });
}

/** The window was hidden or shown. A hidden one keeps its focus but stops
 *  counting as on screen. Coming back to a window whose open chat finished
 *  meanwhile puts the chat on screen again, so its dot clears like on opening
 *  it. The flag goes first: the server ignores a read from a hidden window. */
export function windowVisibilityChanged(): void {
  const sock = getSocket();
  const open = sock && sock.readyState === WebSocket.OPEN;
  const hidden = document.visibilityState === "hidden";
  if (open) sock.send(JSON.stringify({ action: "set_window_hidden", hidden }));
  const sessionId = useSessionStore.getState().currentSessionId;
  if (hidden || !sessionId) return;
  if (!useSessionStore.getState().conversations[sessionId]?.unread) return;
  markSessionReadLocally(sessionId);
  if (open) sock.send(JSON.stringify({ action: "mark_session_read", session_id: sessionId }));
}
