/**
 * What the Activity panel knows of a conversation's agents from what is
 * open now: the executions that have not ended, the programs and calls
 * still going, and the roster's facts of the sub-agents among them.
 *
 * Everything that ended is told by the chart's own runs, so nothing here
 * grows with the conversation. Each execution says which sub-agents it is
 * part of, which asked branches its run is on and which scheduled task
 * started it.
 */
import type { ExecutionSnapshot } from "./execution-debugger";
import type { ActiveToolCall, ManagedProcess } from "@/lib/net/execution/process-client";
import type { RosterFacts } from "@/lib/net/execution/activity-roster-client";
import { canExecuteAction } from "./execution-debugger.ts";
import { rosterLive, rosterNeedsReader, rosterStatus, type RosterLook, type RosterStatus } from "./agent-roster.ts";

const LIVE = new Set(["queued", "running", "pausing", "cancelling"]);

export function executionPending(item: ExecutionSnapshot): boolean {
  return item.status === "paused" || (item.status === "reconciliation_required"
    && item.effect_summary?.provider_response_incomplete !== true);
}

export function startedAt(item: ExecutionSnapshot): number {
  return item.started_at ?? item.updated_at ?? 0;
}

export interface OpenAgents {
  /** How many things wait for the reader in a sub-agent and under it. */
  waitsUnder: (jobId: string) => number;
  /** How a sub-agent stands. `ended`: how the runs say it came out, for one
   *  of which nothing is open. */
  statusOf: (jobId: string, facts: RosterFacts | null, ended: "err" | "rest") => RosterStatus;
  /** What a main agent holds: its branch's key, or null when the
   *  conversation is one branch and holds everything. */
  mainAgent: (branch: string | null) => MainAgentNow;
}

export interface MainAgentNow {
  /** What waits for the reader: its own questions and the sub-agents that wait. */
  waiting: number;
  /** The topmost sub-agents that can still be stopped: a stop reaches what they started. */
  stoppable: ExecutionSnapshot[];
  /** When the oldest of its own runs still going began. */
  since: number | null;
  /** The call it is waiting on right now, if one is out. */
  call: ActiveToolCall | null;
}

export function openAgents({ executions, programs, calls, facts, approvals }: {
  executions: readonly ExecutionSnapshot[];
  /** The programs going now. */
  programs: readonly ManagedProcess[];
  calls: readonly ActiveToolCall[];
  /** The roster's facts, by sub-agent. */
  facts: Readonly<Record<string, RosterFacts>>;
  /** The executions whose question in the chat is an approval. */
  approvals: ReadonlySet<string>;
}): OpenAgents {
  const byId = new Map(executions.map(item => [item.execution_id, item]));
  const agentsOf = (item: ExecutionSnapshot | undefined) => item?.sub_agents ?? [];
  // A run cut short with a call still out is history, not a question.
  const cutShort = new Set(calls.filter(call => call.status !== "running").map(call => call.execution_id));
  const waits = executions.filter(item => item.status === "paused" && !cutShort.has(item.execution_id));
  const under = new Map<string, ExecutionSnapshot[]>();
  for (const item of waits) for (const id of agentsOf(item)) under.set(id, [...(under.get(id) ?? []), item]);
  const going = new Set([
    ...executions.filter(item => LIVE.has(item.status)).flatMap(agentsOf),
    ...calls.filter(call => call.status === "running").flatMap(call => agentsOf(byId.get(call.execution_id))),
    ...programs.flatMap(program => program.sub_agents ?? []),
  ]);
  const statusOf: OpenAgents["statusOf"] = (jobId, known, ended) => {
    const waiting = under.get(jobId);
    const look: RosterLook = waiting ? (waiting.some(item => approvals.has(item.execution_id)) ? "approval" : "input")
      : going.has(jobId) ? "run" : ended;
    return rosterStatus(look, known);
  };
  // A scheduled run's sub-agent is the task's, unless it waits for the reader.
  const helpers = executions.filter(item => agentsOf(item)[0] === item.execution_id && (!item.scheduled_task_id || under.has(item.execution_id)))
    .map(item => ({ item, status: statusOf(item.execution_id, facts[item.execution_id] ?? null, "rest") }));

  const mainAgent = (branch: string | null): MainAgentNow => {
    const holds = (item: ExecutionSnapshot) => branch === null || Boolean(item.branches?.includes(branch));
    const own = executions.filter(item => !agentsOf(item).length && !item.scheduled_task_id && holds(item));
    const ownIds = new Set(own.map(item => item.execution_id));
    const waitingHelpers = new Set([
      ...waits.filter(holds).flatMap(agentsOf),
      ...helpers.filter(({ item, status }) => holds(item) && rosterNeedsReader(status)).map(({ item }) => item.execution_id),
    ]);
    const canStop = new Map(helpers.filter(({ item, status }) => holds(item) && rosterLive(status) && canExecuteAction(item, "cancel"))
      .map(({ item }) => [item.execution_id, item]));
    const live = own.filter(item => LIVE.has(item.status)).map(startedAt);
    return {
      waiting: waits.filter(item => ownIds.has(item.execution_id)).length + waitingHelpers.size,
      stoppable: [...canStop.values()].filter(item => !agentsOf(item).slice(1).some(id => canStop.has(id))),
      since: live.length ? Math.min(...live) : null,
      call: calls.filter(call => call.status === "running" && ownIds.has(call.execution_id)).at(-1) ?? null,
    };
  };
  return { waitsUnder: jobId => under.get(jobId)?.length ?? 0, statusOf, mainAgent };
}
