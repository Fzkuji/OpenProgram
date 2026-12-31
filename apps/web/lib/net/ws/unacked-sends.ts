/** Sends written to the socket that have no answer yet. */
import { sendStops } from "@/lib/chat/run/stop-records";
import {
  clearPendingFirstAck,
  rejectPendingUserText,
  getPendingUserRequestId,
  getPendingUserMessageId,
  getPendingUserBranchId,
  pendingUserSessions,
} from "@/lib/chat/send/pending-user-text";
import { finishStoppedSend } from "@/lib/chat/run/pending-stop";
import { STOPPED } from "@/lib/chat/send/queue-storage";
import { forgetQueuedSends } from "@/lib/chat/send/send-queue";
import { staleHistoryRead } from "@/lib/chat/history/session-history";
import { selectRow, useSessionStore } from "@/lib/session-store";

/** Both ACK consumers check ownership before touching a draft, including
 * its pending Agent, channel, first-read rows and optimistic Stop. */
export function conflictsWithPendingAck(
  sid: string,
  frame: {
    client_request_id?: string; msg_id?: string; execution_id?: string;
    admitted_branch_id?: string; first_read?: { window?: unknown };
  },
): boolean {
  const stopped = sendStops[sid];
  const pending = getPendingUserRequestId(sid);
  const state = useSessionStore.getState();
  // Replaying an obsolete ACK must not consume a later draft or change
  // focus. A matching pending send still needs its own ACK bookkeeping.
  if (!pending && ((frame.execution_id && state.executionUpdateOrders[frame.execution_id]?.terminal)
    || staleHistoryRead(sid, frame.first_read?.window))) return true;
  const branch = pending && getPendingUserBranchId(sid);
  if (branch && frame.admitted_branch_id && frame.admitted_branch_id !== branch) return true;
  const requestId = pending || stopped?.clientRequestId;
  if (frame.client_request_id && requestId && frame.client_request_id !== requestId) return true;
  if (!stopped?.clientRequestId && stopped?.targetMessageId && frame.msg_id && stopped.targetMessageId !== frame.msg_id) return true;
  // The running turn may be another message's: this one was sent to wait for it.
  const owner = pending ? undefined : state.runningTasks[sid];
  return Boolean(owner?.client_request_id && frame.client_request_id && owner.client_request_id !== frame.client_request_id);
}

/** Whether a frame answers the send waiting for its ACK in `sid`. A frame
 *  echoing a `client_request_id` answers only that request; one naming none
 *  answers the session's pending send, as older servers' frames do. */
export function frameNamesPendingSend(
  sid: string,
  frame: object | undefined,
): boolean {
  const echoed = (frame as { client_request_id?: unknown } | undefined)?.client_request_id;
  if (typeof echoed !== "string" || !echoed) return true;
  return echoed === getPendingUserRequestId(sid);
}

/** The optimistic bubble goes: the message is not in the transcript, its row
 *  in the send queue or on the Worker's list shows it. */
export function dropSendRow(sid: string): void {
  const rowId = getPendingUserMessageId(sid);
  const store = useSessionStore.getState();
  if (rowId && selectRow(sid, rowId)(store)) store.applyLocalChange(sid, { kind: "local_remove", rowId });
}

/** Free the running slot the send took before its answer. One that names a
 *  turn stays. */
export function releaseSendSlot(sid: string, requestId: string): void {
  const store = useSessionStore.getState();
  const owner = store.runningTasks[sid];
  if (owner?.client_request_id === requestId && !owner.msg_id && !owner.execution_id) {
    store.setRunningTaskFor(sid, null);
  }
}

/** A refusal ends the wait for this request: its bubble goes, and its row in
 * the send queue says why. Retire its Stop first: the refusal is then what the
 * Stop asked for. */
export function rejectUnadmittedSend(sid: string, reason?: string, detail?: string): void {
  const requestId = getPendingUserRequestId(sid);
  const released = requestId && finishStoppedSend(sid, requestId);
  dropSendRow(sid);
  clearPendingFirstAck(sid);
  const stopped = released && reason !== "request_conflict" && reason !== "session_deleted";
  rejectPendingUserText(sid, stopped ? { code: STOPPED } : { code: reason, detail });
  // The direct refusal can arrive before the deletion broadcast. Retire
  // all following rows before releasing this request's running slot.
  if (requestId && reason === "session_deleted") forgetQueuedSends([sid]);
  if (requestId) releaseSendSlot(sid, requestId);
}

/** A missing receipt says nothing about server-side execution. The message
 * stays in the send queue under its id; only this request's local reservation
 * is released. After a Stop it is not sent again by itself: the Worker keeps
 * that Stop for the id, and the person asks for a new run. */
export function unconfirmedSend(sid: string, requestId: string): void {
  if (requestId !== getPendingUserRequestId(sid)) return;
  const stopped = sendStops[sid]?.clientRequestId === requestId;
  dropSendRow(sid);
  clearPendingFirstAck(sid);
  // Left behind, the Stop would end the next message's turn instead.
  if (stopped) delete sendStops[sid];
  rejectPendingUserText(sid, stopped ? { code: STOPPED } : { unanswered: true });
  releaseSendSlot(sid, requestId);
}

/** A closed socket ends every send still waiting for its answer: that can
 *  only come on the socket that carried the send. */
export function settleSendsOnDisconnect(): void {
  for (const sid of pendingUserSessions()) {
    const requestId = getPendingUserRequestId(sid);
    if (requestId) unconfirmedSend(sid, requestId);
    clearPendingFirstAck(sid);
  }
}
