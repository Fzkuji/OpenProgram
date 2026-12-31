import { finishAdmission } from "./chat-admission";
import type { SendRequest } from "./send-request.ts";

/**
 * The message a conversation has written to the socket and that has no answer
 * yet, keyed by chat key: one at a time.
 *
 * `sendChatMessage` stores the text here right before writing it to the
 * socket; `lib/net/ws/chat-stream.ts` reads it back on `chat_ack` to build the
 * user bubble (the server does not echo web-originated user turns), and
 * `lib/net/ws/frames/chat.ts` reads it for the sidebar preview and then clears
 * it. The message itself stays in the send queue until the answer
 * (send-queue.ts), which these callbacks tell of it.
 *
 * The first-ACK marks are only used for provisional (`local_*`) keys: "the
 * first message of this draft is on its way".
 */

/** Why a send ended without being taken. */
export interface SendRejection {
  /** The server's refusal code; absent when no answer came. */
  code?: string;
  /** The server's words for it. */
  detail?: string;
  /** The send; its `outcome` says whether the message may have been taken. */
  request?: SendRequest;
}

export type RejectCallback = (rejection: SendRejection) => void;

export interface PendingUserTextOptions {
  onAck?: () => void;
  onReject?: RejectCallback;
  messageId?: string;
  /** The `client_request_id` the chat frame carried; the server echoes it
   *  on chat_ack and on errors before the ACK, naming this exact turn. */
  requestId?: string;
  /** The branch the frame named. */
  branchId?: string | null;
}

interface PendingSend extends PendingUserTextOptions {
  text: string;
  timestamp: number;
}

const pending = new Map<string, PendingSend>();
const firstAck = new Set<string>();

export function getPendingUserText(sessionId: string): string | undefined {
  return pending.get(sessionId)?.text;
}

export function hasPendingUserText(sessionId: string): boolean {
  return pending.has(sessionId);
}

export function getPendingUserTimestamp(sessionId: string): number | undefined {
  return pending.get(sessionId)?.timestamp;
}

export function setPendingUserText(
  sessionId: string,
  text: string,
  timestamp = Date.now(),
  options?: PendingUserTextOptions,
): void {
  pending.set(sessionId, { ...(options ?? pending.get(sessionId)), text, timestamp });
}

export function clearPendingUserText(sessionId: string): void {
  pending.delete(sessionId);
  finishAdmission(sessionId);
}

/** The `client_request_id` of the turn waiting for its ACK, if any. */
export function getPendingUserRequestId(sessionId: string): string | undefined {
  return pending.get(sessionId)?.requestId;
}

export function getPendingUserBranchId(sessionId: string): string | null {
  return pending.get(sessionId)?.branchId ?? null;
}

export function getPendingUserMessageId(sessionId: string): string | undefined {
  return pending.get(sessionId)?.messageId;
}

/** Run the callback registered for the exact message once it is taken. */
export function acknowledgePendingUserText(sessionId: string): void {
  finishAdmission(sessionId);
  const send = pending.get(sessionId);
  const callback = send?.onAck;
  if (send) delete send.onAck;
  try {
    callback?.();
  } catch (error) {
    console.error("[pending-user-text] ACK cleanup failed:", error);
  }
}

/** The sessions with a send waiting for its ACK. */
export function pendingUserSessions(): string[] {
  return [...new Set([...pending.keys(), ...firstAck])];
}

/** End the send waiting for its ACK: it was not taken.
 *  `unanswered`: no answer said whether the server accepted it. */
export function rejectPendingUserText(
  sessionId: string,
  { code, detail, unanswered = false }: { code?: string; detail?: string; unanswered?: boolean } = {},
): void {
  const send = pending.get(sessionId);
  pending.delete(sessionId);
  try {
    send?.onReject?.({
      ...(code ? { code } : {}), ...(detail ? { detail } : {}),
      ...(send.requestId ? { request: {
        requestId: send.requestId, branchId: send.branchId ?? null, outcome: unanswered ? "unanswered" : "refused",
      } } : {}),
    });
  } catch (error) {
    console.error("[pending-user-text] rejection cleanup failed:", error);
  }
  finishAdmission(sessionId);
}

export function hasPendingFirstAck(sessionId: string): boolean {
  return firstAck.has(sessionId);
}

export function setPendingFirstAck(sessionId: string): void {
  firstAck.add(sessionId);
}

export function clearPendingFirstAck(sessionId: string): void {
  firstAck.delete(sessionId);
}
