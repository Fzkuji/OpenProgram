/** What the chat and the terminal say of a tool call in each state, and how
 *  they draw it: the one table of both.
 *
 *  The server reads the state (openprogram/state/messages/call_state.py) and
 *  sends it on the call's block, with the reason and the note it knows. */
import type { AssistantBlock } from "./rows.ts";
import type { CallReason, CallState } from "./wire-types.generated.ts";

type Text = (en: string, zh: string) => string;
type Call = Pick<AssistantBlock, "state" | "reason" | "note">;

export interface CallWords {
  /** Said on the call's row. None where its result or its progress says it. */
  row?: [en: string, zh: string];
  /** Said of this many calls in the heading of their group. None for calls
   *  that run or ran: the heading names what they do. */
  heading?: (count: number) => [en: string, zh: string];
  /** Named as under way, or drawn as an error. */
  tone?: "running" | "error";
  /** The status of the detail panel. */
  status: string;
}

/** By the reason, where there is one, else by the state. */
const CALLS: Record<CallState | CallReason, CallWords> = {
  queued: { row: ["Queued", "排队中"], heading: (n) => [`${n} queued`, `${n} 个排队中`], status: "pending" },
  waiting: { row: ["Waiting", "等待中"], heading: (n) => [`${n} waiting`, `${n} 个等待中`], status: "pending" },
  approval: {
    row: ["Waits for approval", "等待审批"], status: "pending",
    heading: (n) => [n === 1 ? "1 step waits for approval" : `${n} steps wait for approval`, `${n} 个步骤等待审批`],
  },
  access: {
    row: ["Waits for system access", "等待系统权限"], status: "pending",
    heading: (n) => [n === 1 ? "1 step waits for system access" : `${n} steps wait for system access`, `${n} 个步骤等待系统权限`],
  },
  answer: { row: ["Waits for an answer", "等待回答"], tone: "running", status: "pending" },
  running: { tone: "running", status: "running" },
  done: { status: "completed" },
  failed: { tone: "error", status: "error" },
  not_run: { row: ["Not run", "未运行"], heading: (n) => [`${n} not run`, `${n} 个未运行`], status: "not_run" },
  declined: { row: ["Declined", "已拒绝"], heading: (n) => [`${n} declined`, `${n} 个已拒绝`], status: "not_run" },
  blocked: { row: ["Not allowed", "未获允许"], heading: (n) => [`${n} not allowed`, `${n} 个未获允许`], status: "not_run" },
  stopped: { row: ["Stopped", "已停止"], tone: "error", status: "cancelled" },
  unknown: { row: ["Result unknown", "结果未知"], tone: "error", status: "unknown" },
};

/** The entry of a call. A reason this version does not know leaves the state. */
export function callWords({ state, reason }: Call): CallWords {
  return (reason && CALLS[reason]) || (state && CALLS[state]) || CALLS.unknown;
}

/** The words of its row, with what the person who declined it said. */
export function callNote(call: Call, text: Text): string | undefined {
  const { row } = callWords(call);
  if (!row) return undefined;
  return call.note ? text(`${row[0]}: ${call.note}`, `${row[1]}：${call.note}`) : text(...row);
}

/** The call is not over. */
export function isCallOpen({ state }: Call): boolean {
  return state === "queued" || state === "waiting" || state === "running";
}
