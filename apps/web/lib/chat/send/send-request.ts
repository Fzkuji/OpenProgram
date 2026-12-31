/** The request id of a message, from its first submit to a definite answer. */

export interface SendRequest {
  requestId: string;
  /** The branch the send named; null when the client did not know it. */
  branchId: string | null;
  /** `unsent`: no frame carried the id yet. `unanswered`: one did and no
   *  answer came. `refused`: the message did not run, or a Stop named it, so
   *  sending it again is a new request. */
  outcome: "unsent" | "unanswered" | "refused";
}

export function newSendRequest(): SendRequest {
  return { requestId: crypto.randomUUID(), branchId: null, outcome: "unsent" };
}

export function readSendRequest(value: unknown): SendRequest | undefined {
  const request = value as SendRequest | null | undefined;
  if (!request || typeof request.requestId !== "string" || !request.requestId || request.requestId.length > 128
    || (request.branchId !== null && (typeof request.branchId !== "string" || !request.branchId.trim()))
    || !["unsent", "unanswered", "refused"].includes(request.outcome)) return undefined;
  return { requestId: request.requestId, branchId: request.branchId, outcome: request.outcome };
}
