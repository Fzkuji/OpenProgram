/**
 * Conversation-list store mirror.
 *
 * The bridge keeps a heavy `runtimeState.conversations` map (per-session
 * messages / graph / head_id used by the legacy DOM renderer). The React
 * sidebar reads from `store.conversations` (a ConvSummary map) instead, so
 * every place that mutates the sidebar-relevant fields of that map also
 * calls through here to keep `store.conversations` authoritative.
 *
 * These helpers call the zustand store directly; the store module is a plain
 * singleton, so there is no React mount-order dependency.
 */

import { useSessionStore, type ConvSummary, type SessionsListMetaPatch } from "@/lib/session-store";

/** Pull only the ConvSummary fields off a (possibly heavy) legacy conv. */
function toSummary(c: Record<string, unknown>): ConvSummary {
  return {
    id: String(c.id),
    title: typeof c.title === "string" ? c.title : "",
    created_at: c.created_at as number | undefined,
    // Recency-sort key. The server sends it and the sidebar sorts on
    // `updated_at || created_at`; dropping it here made every reloaded row
    // fall back to created_at (0 for persisted rows) so a fresh session
    // sank to the bottom after refresh.
    updated_at: c.updated_at as number | undefined,
    agent_id: (c.agent_id as string | null | undefined) || undefined,
    source: (c.source as string | null | undefined) || undefined,
    origin: (c.origin as string | null | undefined) || undefined,
    peer_display: (c.peer_display as string | null | undefined) || undefined,
    channel: (c.channel as string | null | undefined) || undefined,
    machine_id: (c.machine_id as string | null | undefined) || undefined,
    harness: (c.harness as string | null | undefined) || undefined,
    model: (c.model as string | null | undefined) || undefined,
    account_id: (c.account_id as string | null | undefined) || undefined,
    peer: (c.peer as string | null | undefined) || undefined,
    preview: (c.preview as string | null | undefined) ?? null,
    pinned: !!c.pinned,
    archived: !!c.archived,
    group: (c.group as string | null | undefined) ?? "",
    status: (c.status as ConvSummary["status"] | null | undefined) || undefined,
    unread: !!c.unread,
    project: (c.project as string | null | undefined) ?? "",
    sort_at: (c.sort_at as number | undefined) || 0,
    sort_since: (c.sort_since as number | undefined) || 0,
    workspace_alignment: (
      c.workspace_alignment as ConvSummary["workspace_alignment"]
    ) ?? undefined,
  };
}

function sameWorkspaceAlignment(
  a: ConvSummary["workspace_alignment"],
  b: ConvSummary["workspace_alignment"],
): boolean {
  if (a === b) return true;
  if (!a || !b) return false;
  return (
    a.status === b.status
    && a.reason === b.reason
    && a.source_head_id === b.source_head_id
    && a.target_head_id === b.target_head_id
    && a.decision === b.decision
  );
}

function sameSummary(a: ConvSummary, b: ConvSummary): boolean {
  return (
    a.id === b.id
    && a.title === b.title
    && a.created_at === b.created_at
    && a.updated_at === b.updated_at
    && a.agent_id === b.agent_id
    && a.source === b.source
    && a.origin === b.origin
    && a.peer_display === b.peer_display
    && a.channel === b.channel
    && a.machine_id === b.machine_id
    && a.harness === b.harness
    && a.model === b.model
    && a.account_id === b.account_id
    && a.peer === b.peer
    && a.preview === b.preview
    && a.pinned === b.pinned
    && a.archived === b.archived
    && a.group === b.group
    && a.status === b.status
    && a.unread === b.unread
    && a.project === b.project
    && a.sort_at === b.sort_at
    && a.sort_since === b.sort_since
    && sameWorkspaceAlignment(a.workspace_alignment, b.workspace_alignment)
  );
}

function toSummaryPreservingIdentity(
  c: Record<string, unknown>,
  existing: Record<string, ConvSummary>,
): ConvSummary {
  const next = toSummary(c);
  const prev = existing[next.id];
  return prev && sameSummary(prev, next) ? prev : next;
}

/** Replace the whole conversation summary map (and optional pagination metadata). */
export function mirrorSetConvs(list: Record<string, unknown>[], meta?: SessionsListMetaPatch): void {
  const store = useSessionStore.getState();
  const existing = store.conversations;
  store.setConversations(list.map((c) => toSummaryPreservingIdentity(c, existing)), meta);
}

/** Merge a page of conversation summaries without dropping existing entries. */
export function mirrorMergeConvs(list: Record<string, unknown>[], meta?: SessionsListMetaPatch): void {
  if (!list.length && !meta) return;
  const store = useSessionStore.getState();
  const existing = store.conversations;
  store.mergeConversations(list.map((c) => toSummaryPreservingIdentity(c, existing)), meta);
}

/** Insert or update one conversation summary. */
export function mirrorUpsertConv(c: Record<string, unknown>): void {
  if (!c || !c.id) return;
  const store = useSessionStore.getState();
  const next = toSummary(c);
  const prev = store.conversations[next.id];
  if (prev && sameSummary(prev, next)) return;
  store.upsertConversation(next);
}
