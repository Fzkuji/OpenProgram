import type { PendingDecision } from "@/lib/session-store/types";
import type { DecisionSubmission } from "./decision-submissions";

type Settlement = Pick<DecisionSubmission, "status" | "error"> | undefined;

export function isSettled(submission: Settlement): boolean {
  const status = submission?.status;
  return status === "answered" || status === "declined" || status === "closed";
}

/** Whether a settled decision keeps a card in the transcript. A settled
 *  permission leaves none: the tool row it gated already shows what ran or
 *  was refused. That holds for one that ended before its answer arrived
 *  (timed out, or allowed by a mode change): the answer did nothing, and a
 *  toast says so. A question that closed, or an answer that failed, still
 *  needs a look. */
export function showsReceipt(
  decision: Pick<PendingDecision, "kind">,
  submission: Settlement,
): boolean {
  if (!isSettled(submission)) return false;
  if (decision.kind !== "approval") return true;
  if (submission?.status === "closed") return false;
  return Boolean(submission?.error);
}
