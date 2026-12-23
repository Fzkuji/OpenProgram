/** The branches of each conversation, as the Worker's last `branches_list`
 *  or the conversation's own read gave them. */
import { create } from "zustand";

export interface BranchRow {
  head_msg_id?: string;
  head_id?: string;
  branch_id?: string;
  name?: string;
  active?: boolean;
  updated_at?: number | null;
  /** A sub-agent's conversation kept in this session, not a branch the user made. */
  sub_agent?: boolean;
  /** A scheduled task's branch; its runs show on the task's page. */
  scheduled_task?: boolean;
  /** Opened by a runtime turn (a Goal continuation, a background-command
   *  notice) in a conversation saved while those were recorded as branches. */
  runtime_started?: boolean;
  [k: string]: unknown;
}

interface BranchList {
  rows: BranchRow[];
  /** Which branches the list names and which one is selected: a list that
   *  says what the one before it did asks for no new reads. */
  signature: string;
}

const NONE: BranchRow[] = [];

export const useBranchLists = create<{ lists: Record<string, BranchList> }>(() => ({ lists: {} }));

/** Conversations whose list still holds. An expired one is shown until the
 *  next list replaces it. */
const current = new Set<string>();

export function branchRows(sessionId: string | null | undefined): BranchRow[] {
  return (sessionId && useBranchLists.getState().lists[sessionId]?.rows) || NONE;
}

export function setBranchRows(sessionId: string, rows: BranchRow[], active: string | null): void {
  const signature = JSON.stringify([
    rows.find((row) => row.head_msg_id === active)?.branch_id ?? active,
    rows.map((row) => [row.branch_id ?? row.head_msg_id, row.name ?? null]),
  ]);
  current.add(sessionId);
  useBranchLists.setState(({ lists }) => ({ lists: { ...lists, [sessionId]: { rows, signature } } }));
}

export function currentBranchLists(): string[] {
  return [...current];
}

/** The list no longer holds; true when it did. */
export function expireBranchList(sessionId: string): boolean {
  return current.delete(sessionId);
}

export function expireBranchLists(): void {
  current.clear();
}

/** A conversation that is gone takes its list with it. */
export function forgetBranchList(sessionId: string): void {
  current.delete(sessionId);
  useBranchLists.setState((state) => {
    if (!state.lists[sessionId]) return state;
    const { [sessionId]: _, ...lists } = state.lists;
    return { lists };
  });
}
