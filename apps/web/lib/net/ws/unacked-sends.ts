/** Sends written to the socket that have no `chat_ack` yet. */
import {
  clearPendingFirstAck,
  rejectPendingUserText,
  getPendingUserRequestId,
  getPendingUserMessageId,
  getPendingUserBranchId,
  hasPendingFirstAck,
  hasPendingUserText,
  pendingUserSessions,
} from "@/lib/chat/send/pending-user-text";
import { finishStoppedSend } from "@/lib/chat/run/pending-stop";
import { forgetQueuedSends } from "@/lib/chat/send/send-queue";
import { staleHistoryRead } from "@/lib/chat/history/session-history";
import { flushSessionDraftState } from "@/lib/chat/send/session-draft-persistence";
import { selectRow, useSessionStore } from "@/lib/session-store";
import { runtimeState } from "@/lib/runtime-bridge/state";

/** Both ACK consumers check ownership before touching a draft, including
 * its pending Agent, channel, first-read rows and optimistic Stop. */
export function conflictsWithPendingAck(
  sid: string,
  frame: {
    client_request_id?: string; msg_id?: string; execution_id?: string;
    admitted_branch_id?: string; first_read?: { window?: unknown };
  },
): boolean {
  const stopped = runtimeState._optimisticStops?.[sid];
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
  const owner = state.runningTasks[sid];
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

/** Whether the send waiting for its ACK is drawn as a message. */
export function pendingSendHasRow(sid: string): boolean {
  const rowId = getPendingUserMessageId(sid);
  return Boolean(rowId && selectRow(sid, rowId)(useSessionStore.getState()));
}

/** The optimistic row of a send that never reached the backend says so. */
export function markSendNotSent(sid: string, rowId: string | undefined, reason = "not_sent"): void {
  const store = useSessionStore.getState();
  if (!rowId || selectRow(sid, rowId)(store)?.status !== "pending") return;
  store.applyLocalChange(sid, { kind: "local_patch", rowId, fields: { status: "error", rawType: "error", errorReason: reason } });
}

/** A definitive refusal ends the wait for this request. Retire its Stop
 * before the draft callback can submit a new message. The optimistic
 * Stop may already have removed the running slot, leaving no transition
 * to resume the waiting queue. Busy refusals require a separate read. */
export function rejectUnadmittedSend(sid: string, reason?: string): void {
  const requestId = getPendingUserRequestId(sid);
  const released = requestId && finishStoppedSend(sid, requestId);
  clearPendingFirstAck(sid);
  const stopped = released && reason !== "request_conflict" && reason !== "session_deleted";
  rejectPendingUserText(sid, { code: stopped ? "stopped_before_admission" : reason });
  // The direct refusal can arrive before the deletion broadcast. Retire
  // all following rows before releasing this request's running slot.
  if (requestId && reason === "session_deleted") forgetQueuedSends([sid]);
  const store = useSessionStore.getState();
  if (released && !store.runningTasks[sid]) store.setRunningTaskFor(sid, null, "always");
}

/** A missing receipt says nothing about server-side execution. Keep the
 * draft recoverable and release only this request's local reservation. */
export function unconfirmedSend(sid: string, requestId: string): void {
  if (requestId !== getPendingUserRequestId(sid)) return;
  markSendNotSent(sid, getPendingUserMessageId(sid), "unconfirmed");
  rejectPendingUserText(sid, { unanswered: runtimeState._optimisticStops[sid]?.clientRequestId !== requestId });
  clearPendingFirstAck(sid);
  if (runtimeState._optimisticStops[sid]?.clientRequestId === requestId) {
    delete runtimeState._optimisticStops[sid];
  }
  const store = useSessionStore.getState();
  const owner = store.runningTasks[sid];
  if (owner?.client_request_id === requestId && !owner.msg_id && !owner.execution_id) {
    store.setRunningTaskFor(sid, null, "always");
  }
}

/** A closed socket ends every send still waiting for its ACK: the ACK can
 *  only come on the socket that carried the send. Their rows show "Not
 *  sent"; a later load drops any the backend did accept. */
export function settleSendsOnDisconnect(): void {
  const store = useSessionStore.getState();
  // A command waits for its ACK without a row (`bubble: false`).
  for (const sid of new Set([...Object.keys(store.messageOrder), ...pendingUserSessions()])) {
    const pending = (store.messageOrder[sid] ?? []).filter((id) => {
      const row = selectRow(sid, id)(store);
      return row?.role === "user" && row.status === "pending";
    });
    if (!pending.length && !hasPendingUserText(sid) && !hasPendingFirstAck(sid)) continue;
    for (const id of pending) markSendNotSent(sid, id, "disconnected");
    // The send's files and draft left the composer when the socket took the
    // frame: its reject callback gives them back. Dropping the callback
    // unrun lost them, with a "Not sent" bubble that cannot retry files.
    // Sending it again unchanged repeats its id, except after a Stop: the
    // Worker keeps that Stop for the id, and the user asks for a new run.
    rejectPendingUserText(sid, { unanswered: !runtimeState._optimisticStops[sid] });
    clearPendingFirstAck(sid);
    // A Stop pressed on that send waits for its ack, which now never comes:
    // left behind, it would stop the next message's turn instead.
    delete runtimeState._optimisticStops[sid];
    // A placeholder that names no turn belongs to that unsent message:
    // "Thinking…" and Stop do not stay under "Not sent". If the backend did
    // take the send, the load after reconnecting puts the run back.
    const task = useSessionStore.getState().runningTasks[sid];
    if (task && !task.execution_id && !task.msg_id) {
      useSessionStore.getState().setRunningTaskFor(sid, null, "always");
    }
  }
}

/** The page goes away (a reload, a closed window) with sends still waiting
 *  for their ACK: their content goes back to the stored draft or queue row
 *  under the same id. The next page's read takes it away again when the
 *  server has the send. The running slots stay: clearing one would write the
 *  next queued message to a socket that is about to close. */
export function returnSendsOnPageHide(): void {
  for (const sid of pendingUserSessions()) {
    rejectPendingUserText(sid, { unanswered: !runtimeState._optimisticStops[sid], leaving: true });
  }
  flushSessionDraftState();
}
