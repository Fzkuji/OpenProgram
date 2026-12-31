/** Join a Stop made during admission to the first matching execution.
 * A reply row is a display anchor. Only a request or an execution is a
 * command target. A repeated frame cannot issue a second command. */
import { sayStopNotSent } from "@/lib/chat/run/stop-notices";
import { executionStops, sendStops } from "@/lib/chat/run/stop-records";
import type { ClearedTaskIdentity } from "@/lib/chat/decisions/running-task-clear";
import { getPendingUserRequestId } from "@/lib/chat/send/pending-user-text";
import { stopOverlay } from "@/lib/chat/transcript/model/apply-transcript-update";
import { sendExecutionCancel } from "@/lib/execution/cancel-execution";
import { getSocket } from "@/lib/net/ws/socket";
import { useSessionStore } from "@/lib/session-store";
import type { RunningTask } from "@/lib/session-store/types";

/** A refusal or terminal receipt can arrive before Stop has an execution
 * to address. Retire only the Stop of that specific send. */
export function finishStoppedSend(sid: string, requestId: string, executionId?: string): boolean {
  // A matching run broadcast can bind the Stop to an execution before the receipt.
  if (stoppingExecution(sid, executionId)) return true;
  if (!requestId || sendStops[sid]?.clientRequestId !== requestId) return false;
  delete sendStops[sid];
  return true;
}

/** The turn a Stop waited to address has ended (`cleared` names it), or the
 * conversation is idle. A send without its ACK is not settled by either. */
export function endPendingStop(sid: string, cleared?: ClearedTaskIdentity): void {
  const stopped = sendStops[sid];
  if (!stopped || (cleared && (!cleared.msg_id || stopped.targetMessageId !== cleared.msg_id))
    || (stopped.clientRequestId && stopped.clientRequestId === getPendingUserRequestId(sid))) return;
  delete sendStops[sid];
}

function sendOnSocket(payload: unknown): boolean {
  const socket = getSocket();
  if (!socket || socket.readyState !== WebSocket.OPEN) return false;
  socket.send(JSON.stringify(payload));
  return true;
}

function stoppingExecution(sid: string, executionId: string | undefined): boolean {
  return Boolean(executionId && Object.values(executionStops).some(
    item => item.sessionId === sid && item.task.execution_id === executionId,
  ));
}

export function bindPendingStop(
  sid: string,
  task: Partial<RunningTask>,
  source: "ack" | "run",
): "unrelated" | "stopping" | "failed" {
  const stopped = sendStops[sid];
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
  if (!eid) {
    // An ACK can give us the message before it gives us the execution.
    if (task.msg_id) stopped.targetMessageId = task.msg_id;
    return "stopping";
  }

  delete sendStops[sid];
  const store = useSessionStore.getState();
  if (store.executionUpdateOrders?.[eid]?.terminal || stoppingExecution(sid, eid)) return "stopping";
  const commandId = stopped.commandId || crypto.randomUUID();
  const version = task.status_version ?? 0;
  if (!stopped.commandId && !sendExecutionCancel(sendOnSocket, eid, version, commandId)) {
    sayStopNotSent();
    return "failed";
  }
  executionStops[commandId] = {
    sessionId: sid,
    task: { session_id: sid, msg_id: task.msg_id || "", execution_id: eid, status_version: version },
    messageId: stopped.messageId || task.reply_id || eid,
    previousMessageStatus: stopped.previousMessageStatus,
  };
  store.applyLocalChange(sid, stopOverlay(task.reply_id || eid, [{ until_command_rejected: commandId }]));
  return "stopping";
}
