import { translateText } from "@/lib/i18n";
import type { ConvSummary } from "./types";

/** What a private chat is called everywhere: nothing it says makes a title. */
export function privateChatTitle(): string {
  return translateText("Private chat", "私密对话");
}

/** The summary a row of the list, a change to it or a load of the
 *  conversation gives; what else they carry stays out of the list. */
export function conversationSummary(c: { id?: unknown; [field: string]: unknown }): ConvSummary {
  return {
    id: String(c.id),
    title: c.private ? privateChatTitle() : typeof c.title === "string" ? c.title : "",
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
    preview: c.private ? null : (c.preview as string | null | undefined) ?? null,
    pinned: !!c.pinned,
    archived: !!c.archived,
    project_id: (c.project_id as string | null | undefined) || undefined,
    group: (c.group as string | null | undefined) ?? "",
    status: (c.status as ConvSummary["status"] | null | undefined) || undefined,
    unread: !!c.unread,
    project: (c.project as string | null | undefined) ?? "",
    private: c.private ? true : undefined,
    not_converted: (c.not_converted as string | null | undefined) || undefined,
    sort_at: (c.sort_at as number | undefined) || 0,
    sort_since: (c.sort_since as number | undefined) || 0,
    workspace_alignment: (
      c.workspace_alignment as ConvSummary["workspace_alignment"]
    ) ?? undefined,
  };
}
