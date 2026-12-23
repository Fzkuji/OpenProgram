/** Join a Stop made during admission to the first matching execution.
 * A reply row is a display anchor. Only a request or an execution is a
 * command target. A repeated frame cannot issue a second command. */
import type { ClearedTaskIdentity } from "@/lib/chat/decisions/running-task-clear";
import { getPendingUserRequestId } from "@/lib/chat/send/pending-user-text";
import { stopOverlay } from "@/lib/chat/transcript/apply-transcript-update";
import { sendExecutionCancel } from "@/lib/execution/cancel-execution";
import { showToast } from "@/lib/format-utils/toast";
import { getSocket, runtimeState } from "@/lib/runtime-bridge/state";
import { useSessionStore } from "@/lib/session-store";
import type { RunningTask } from "@/lib/session-store/types";

/** The same Stop owns both the provisional target and the queue wait.
 * An ACK, run event or snapshot may be the first to supply the execution. */
export interface StopHold {
  executionId?: string;
  targetMessageId?: string;
  intent?: (typeof runtimeState._optimisticStops)[string];
  asked?: boolean;
  timer?: ReturnType<typeof setTimeout>;
  check?: ReturnType<typeof setTimeout>;
}
const holds = new Map<string, StopHold>();
export const stopHolds: ReadonlyMap<string, StopHold> = holds;

export function startStopHold(sid: string, executionId?: string): StopHold {
  const task = useSessionStore.getState().runningTasks[sid];
  const intent = executionId ? undefined : runtimeState._optimisticStops[sid];
  const prior = holds.get(sid);
  if (prior) finishStopHold(sid);
  const hold: StopHold = {
    executionId: executionId || undefined,
    targetMessageId: intent?.targetMessageId || task?.msg_id || undefined,
    intent,
  };
  holds.set(sid, hold);
  return hold;
}

/** A refusal or terminal receipt can arrive before Stop has an execution
 * to address. Retire only the hold created for that specific send. */
export function finishStoppedSend(sid: string, requestId: string, executionId?: string): boolean {
  const hold = holds.get(sid);
  // Stop may follow a broadcast that already named the execution. This
  // hold has an execution instead of a provisional request intent.
  if (hold?.executionId && executionId) {
    if (hold.executionId !== executionId) return false;
    return finishStopHold(sid, { execution_id: executionId });
  }
  // A matching run broadcast can bind the intent to an execution before
  // the receipt. The hold retains the intent after the optimistic UI drops it.
  const stopped = runtimeState._optimisticStops[sid] ?? hold?.intent;
  if (!requestId || stopped?.clientRequestId !== requestId) return false;
  if (hold && (hold.intent !== stopped || (hold.executionId && hold.executionId !== executionId))) return false;
  finishStopHold(sid);
  if (runtimeState._optimisticStops[sid] === stopped) delete runtimeState._optimisticStops[sid];
  return true;
}

/** A named clear must refer to the held operation. An authoritative idle
 * snapshot can also retire an unbound reservation. Avoid a delayed module
 * import here: a new Stop can replace the old one in the same event loop. */
export function finishStopHold(sid: string, cleared?: ClearedTaskIdentity): boolean {
  const hold = holds.get(sid);
  if (!hold) return true;
  if (cleared) {
    if (hold.executionId && cleared.execution_id) {
      if (hold.executionId !== cleared.execution_id) return false;
    } else if (hold.targetMessageId) {
      if (hold.targetMessageId !== cleared.msg_id) return false;
    } else if (hold.executionId || hold.intent?.clientRequestId) {
      return false;
    }
  }
  if (hold.timer !== undefined) clearTimeout(hold.timer);
  if (hold.check !== undefined) clearTimeout(hold.check);
  holds.delete(sid);
  // An idle snapshot taken before the ACK does not settle a local send.
  if (hold.intent && runtimeState._optimisticStops[sid] === hold.intent
    && (!hold.intent.clientRequestId || hold.intent.clientRequestId !== getPendingUserRequestId(sid))) {
    delete runtimeState._optimisticStops[sid];
  }
  return true;
}

function sendOnSocket(payload: unknown): boolean {
  const socket = getSocket();
  if (!socket || socket.readyState !== WebSocket.OPEN) return false;
  socket.send(JSON.stringify(payload));
  return true;
}

function stoppingExecution(sid: string, executionId: string | undefined): boolean {
  return Boolean(executionId && Object.values(runtimeState._optimisticCancels).some(
    item => item.sessionId === sid && item.task.execution_id === executionId,
  ));
}

export function bindPendingStop(
  sid: string,
  task: Partial<RunningTask>,
  source: "ack" | "run",
): "unrelated" | "stopping" | "failed" {
  const stopped = runtimeState._optimisticStops[sid];
  const eid = task.execution_id;
  if (!stopped) return stoppingExecution(sid, eid) ? "stopping" : "unrelated";
  if (stopped.clientRequestId && !(stopped.targetMessageId && !task.client_request_id)) {
    if (task.client_request_id !== stopped.clientRequestId
      && (source !== "ack" || task.client_request_id)) return "unrelated";
  } else if (stopped.targetMessageId) {
    if (stopped.targetMessageId !== task.msg_id) return "unrelated";
  } else if (source !== "ack") {
    return "unrelated";
  }
  const hold = holds.get(sid);
  if (hold?.intent === stopped) {
    if (task.msg_id) hold.targetMessageId = task.msg_id;
    if (eid) hold.executionId = eid;
  }
  if (!eid) {
    // An ACK can give us the message before it gives us the execution.
    if (task.msg_id) stopped.targetMessageId = task.msg_id;
    return "stopping";
  }

  delete runtimeState._optimisticStops[sid];
  const store = useSessionStore.getState();
  if (store.executionUpdateOrders?.[eid]?.terminal || stoppingExecution(sid, eid)) return "stopping";
  const commandId = stopped.commandId || crypto.randomUUID();
  const version = task.status_version ?? 0;
  if (!stopped.commandId && !sendExecutionCancel(sendOnSocket, eid, version, commandId)) {
    if (hold?.intent === stopped) finishStopHold(sid);
    showToast("Could not send the stop request. Reconnect and try again.", { tone: "error" });
    return "failed";
  }
  runtimeState._optimisticCancels[commandId] = {
    sessionId: sid,
    task: { session_id: sid, msg_id: task.msg_id || "", execution_id: eid, status_version: version },
    messageId: stopped.messageId || task.reply_id || eid,
    previousMessageStatus: stopped.previousMessageStatus,
  };
  store.applyLocalChange(sid, stopOverlay(task.reply_id || eid, [{ until_command_rejected: commandId }]));
  return "stopping";
}
