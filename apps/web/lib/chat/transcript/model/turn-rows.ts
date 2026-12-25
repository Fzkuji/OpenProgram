/** The rows of a read or an update, as the store holds them.
 *
 *  Every tool block has the state of its call. The server sends it; a linked
 *  computer with an older version does not, and its blocks get one here, so
 *  everything past this point reads `state` alone. The turns are left as sent:
 *  a history window counts their bytes as they travelled. */
import type { WireTurn } from "./history-window.ts";
import { isOpen, isStopped } from "./row-status.ts";
import type { AssistantBlock, ChatMsg } from "./rows.ts";
import type { CallState } from "./wire-types.generated.ts";

const OUTCOMES: Record<string, CallState> = {
  completed: "done", success: "done", failed: "failed", error: "failed",
  not_started: "not_run", cancelled: "stopped", interrupted: "unknown", unknown: "unknown",
};

const isUnstated = (block: AssistantBlock) => block.type === "tool" && !block.state;

function stateOf(block: AssistantBlock, status: ChatMsg["status"]): CallState {
  const found = OUTCOMES[block.outcome ?? ""];
  if (found && found !== "done") return found;
  if (block.is_error) return "failed";
  if (found || block.result != null || block.provider_executed) return "done";
  if (isOpen(status)) return "running";
  // A call its ended reply says nothing more of ended with it.
  return isStopped(status) ? "stopped" : status === "error" ? "unknown" : "done";
}

export function withCallStates(row: ChatMsg): ChatMsg {
  if (!row.blocks?.some(isUnstated)) return row;
  return { ...row, blocks: row.blocks.map((block) => (isUnstated(block) ? { ...block, state: stateOf(block, row.status) } : block)) };
}

export function rowsOfTurns(turns: readonly WireTurn[]): ChatMsg[] {
  return turns.flatMap((turn) => turn.rows as unknown as ChatMsg[]).map(withCallStates);
}
