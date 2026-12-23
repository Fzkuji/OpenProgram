import type { RunningTask } from "@/lib/session-store/types";

/** Decide whether a running_task_clear should idle this session.

A queued "stop current and send now" releases the old turn, then starts
the next immediately. The old turn still emits running_task_clear /
cancelled / result. Treating that as "session idle" makes the new turn
look finished the moment it starts.

Honor the clear only when it names the same execution the slot holds.
A just-sent placeholder (no msg_id yet) and a newer execution both
survive a stale or unscoped clear.
*/

export type RunningTaskIdentity = {
  msg_id?: string;
  execution_id?: string;
  started_at?: number;
  client_request_id?: string;
  op_id?: string;
};

export type ClearedTaskIdentity = {
  msg_id?: string;
  execution_id?: string;
};

/** Two identities name the same turn: by execution when both know theirs,
 *  else by message. A slot learned before admission (a load during the
 *  reservation) names only its message, and a clear may too. */
export function shouldHonorRunningTaskClear(
  current: RunningTaskIdentity | undefined,
  cleared?: ClearedTaskIdentity,
): boolean {
  if (!current) return true;
  const execution = (current.execution_id || "").trim();
  const clearedExecution = (cleared?.execution_id || "").trim();
  if (execution && clearedExecution) return execution === clearedExecution;
  const mid = (current.msg_id || "").trim();
  return Boolean(mid && mid === (cleared?.msg_id || "").trim());
}

/** A projection is sequenced within one execution. Only the server's
 *  ordered run state can replace a different foreground owner. */
export function canProjectForegroundTask(
  current: RunningTaskIdentity | undefined,
  incoming: RunningTaskIdentity,
): boolean {
  if (!current) return true;
  if (current.execution_id) return current.execution_id === incoming.execution_id;
  if (current.op_id && incoming.op_id) return current.op_id === incoming.op_id;
  if (current.client_request_id && incoming.client_request_id) {
    return current.client_request_id === incoming.client_request_id;
  }
  return Boolean(current.msg_id && current.msg_id === incoming.msg_id);
}

/** Combine partial views of the ordered run slot. When an identifier
 * changes, no field from the previous operation can follow it. */
export function projectRunTask(
  sessionId: string,
  current: RunningTask | undefined,
  incoming: Partial<RunningTask>,
): RunningTask {
  const continuing = current && sameRun(current, incoming) ? current : undefined;
  const version = typeof incoming.status_version === "number"
    ? Math.max(incoming.status_version, continuing?.status_version ?? 0)
    : continuing?.status_version;
  return {
    ...continuing,
    session_id: sessionId,
    ...(incoming.branch_id ? { branch_id: incoming.branch_id } : {}),
    msg_id: incoming.msg_id || continuing?.msg_id || "",
    ...(incoming.reply_id ? { reply_id: incoming.reply_id } : {}),
    ...(incoming.execution_id ? { execution_id: incoming.execution_id } : {}),
    ...(incoming.client_request_id ? { client_request_id: incoming.client_request_id } : {}),
    ...(incoming.op_kind ? { op_kind: incoming.op_kind } : {}),
    ...(incoming.op_id ? { op_id: incoming.op_id } : {}),
    ...(incoming.func_name ? { func_name: incoming.func_name } : {}),
    ...(typeof incoming.started_at === "number" ? { started_at: incoming.started_at } : {}),
    ...(version !== undefined ? { status_version: version } : {}),
  };
}

function sameRun(current: RunningTaskIdentity, incoming: RunningTaskIdentity): boolean {
  if (current.execution_id && incoming.execution_id) return current.execution_id === incoming.execution_id;
  if (current.op_id && incoming.op_id) return current.op_id === incoming.op_id;
  if (current.client_request_id && incoming.client_request_id) {
    return current.client_request_id === incoming.client_request_id;
  }
  if (current.msg_id && incoming.msg_id) return current.msg_id === incoming.msg_id;
  return !(incoming.execution_id || incoming.op_id || incoming.client_request_id || incoming.msg_id);
}
