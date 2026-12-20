/** What Activity adds to the open executions the page holds: the status and
 *  usage of each helper still going, what each branch's helpers cost, and
 *  the messages this conversation sent that nobody has answered yet. */
import { jsonFetch } from "../fetch-client";

export interface RosterFacts {
  /** running, needs approval, needs input, stalled, idle or failed. */
  agent_status: string | null;
  /** Admitted but still waiting for a free slot. */
  queued: boolean;
  /** Tokens and cost of the helper and every helper under it; its own
   *  tool calls. A value the server cannot give is null. */
  usage: { tokens: number | null; cost_usd: string | null; tool_calls: number | null } | null;
}

export interface OutgoingSend {
  kind: "outgoing";
  job_id: string;
  sender: string;
  to_session: string;
  to_head?: string | null;
  /** The name of who it was sent to. */
  to: string;
  /** waiting until the other side starts on it, relaying while waiting on a downstream relay, then its agent status. */
  status: "waiting" | "relaying" | (string & {});
  sent_at: number | null;
}

export interface ActivityRoster {
  /** The helpers still going, by Job id, which is the helper's execution id. */
  agents: Record<string, RosterFacts>;
  outgoing: OutgoingSend[];
  /** Dollars the helpers of each asked branch cost (`""`: of the whole
   *  conversation, when none is asked); null when no price is known. */
  costs: Record<string, string | null>;
}

export function getActivityRoster(sessionId: string, heads: readonly string[], signal?: AbortSignal): Promise<ActivityRoster> {
  const params = new URLSearchParams(heads.map(head => ["head", head])).toString();
  return jsonFetch<ActivityRoster>(`/api/session/${encodeURIComponent(sessionId)}/activity/roster${params ? `?${params}` : ""}`, { signal, cache: "no-store" });
}
