"use client";

/**
 * The conversation's branches as the Branches panel and the DAG know them
 * (lib/chat/branch-lists.ts): name, which one is checked out, and
 * each one's lane colour in the graph as it was last drawn.
 * Sub-agents' own conversations and scheduled tasks' branches are left out.
 * A branch the runtime opened and no person wrote on stays in, marked
 * `runtimeStarted`, unless it is the one checked out: it is not a branch
 * the reader made, and a list of the reader's branches leaves it out.
 */
import { useMemo } from "react";
import { useBranchLists, type BranchRow } from "@/lib/chat/branch-lists";
import { laneColors } from "@/lib/runtime-bridge/dag/store/lane-colors";
import { LANE_COLORS } from "@/lib/format-utils/lane-colors";

export type ConversationBranch = { branchId?: string; head: string; name: string | null; active: boolean; color: string; updatedAt: number | null; runtimeStarted: boolean };

function shown(rows: BranchRow[]): ConversationBranch[] {
  const colors = laneColors();
  // A sub-agent's own conversation is reached through its main agent.
  return rows.map((row, index) => ({
    branchId: row.branch_id, head: row.head_msg_id ?? "", name: row.name || null, active: Boolean(row.active),
    color: colors[row.head_msg_id ?? ""] || LANE_COLORS[index % LANE_COLORS.length],
    updatedAt: row.updated_at ?? null, runtimeStarted: Boolean(row.runtime_started) && !row.active, subAgent: Boolean(row.sub_agent) || (Boolean(row.scheduled_task) && !row.active),
  })).filter(row => !row.subAgent).map(({ subAgent: _, ...row }) => row);
}

export function useConversationBranches(sessionId: string | null): ConversationBranch[] {
  const rows = useBranchLists((state) => (sessionId ? state.lists[sessionId]?.rows : undefined));
  return useMemo(() => (rows ? shown(rows) : []), [rows]);
}
