/** How the page reads an answer to a `chat` frame that is no acknowledgement:
 *  the same rule as `openprogram/interfaces/send_refusal.py`, tested with the
 *  same frames (`tests/fixtures/sending/refusal_frames.json`). */
import { SEND_REFUSALS } from "./wire.generated.ts";

export interface Transmission {
  sessionId: string;
  /** The `request_id` of the write that waits for its answer. */
  requestId: string | undefined;
  clientRequestId: string;
  /** An earlier write of the send had no definite answer and may have been
   *  taken: refusing this one does not say that nothing ran. */
  repeated?: boolean;
}

export interface SendAnswer {
  code: string;
  /** Nothing ran. Otherwise the message may be running. */
  refused: boolean;
}

/** Null when the frame is about something else. */
export function sendAnswer(
  frame: { type?: unknown; error?: unknown; data?: Record<string, unknown> }, send: Transmission,
): SendAnswer | null {
  let source: Record<string, unknown>;
  let code: unknown;
  if (frame.type === "error") {
    // The connection of another computer reports its stream errors under the
    // same type, with the turn's payload in `data`.
    if (frame.error !== "forbidden" || "data" in frame) return null;
    source = frame as Record<string, unknown>;
    code = "forbidden";
  } else if ((frame.type === "action_error" || frame.type === "operation_error") && frame.data) {
    source = frame.data;
    code = source.code;
  } else return null;
  if (source.action !== "chat" || source.session_id !== send.sessionId
    || !send.requestId || source.request_id !== send.requestId
    || (source.client_request_id !== undefined && source.client_request_id !== send.clientRequestId)) return null;
  const known = typeof code === "string" ? code : "";
  return { code: known, refused: !send.repeated && Object.hasOwn(SEND_REFUSALS, known) };
}
