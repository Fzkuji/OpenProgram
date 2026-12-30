"use client";

/**
 * Thin shell entry points for session decision panels and receipts.
 *
 * The card body, queue state machine, `AnswerSummary`, and styles stay behind
 * `shellPart` (`./decision-cards-body`) so idle chats incur zero extra shell
 * bundle bytes and zero extra commits while typing or streaming.
 */
import { useMemo } from "react";
import { useSessionStore } from "@/lib/session-store";
import { useDecisionSubmissions } from "@/lib/chat/decisions/decision-submissions";
import { isSettled, showsReceipt } from "@/lib/chat/decisions/decision-receipts";
import { shellPart } from "@/components/shell-part";

const DecisionCardsBody = shellPart(() => import("./decision-cards-body").then((m) => m.DecisionCardsBody));

/** Replies that hold a settled card, so the transcript can place it under them. */
export function useDecisionAnchors(sessionId: string | null): ReadonlySet<string> {
  const submissions = useDecisionSubmissions((s) => s.submissions);
  const pending = useSessionStore((s) => s.pendingDecisions);
  const key = sessionId ? Object.values(submissions)
    .filter(submission => submission.decision.sessionId === sessionId && showsReceipt(submission.decision, submission))
    .map(submission => pending.find(p => p.id === submission.decision.id)?.anchorId ?? submission.decision.anchorId ?? "")
    .filter(Boolean).sort().join("\n") : "";
  return useMemo(() => new Set(key ? key.split("\n") : []), [key]);
}

/** Completed receipts stay in conversation history, under the reply they were asked in. */
export function DecisionOutputs({ sessionId, anchorId, placed }: {
  sessionId: string | null;
  anchorId?: string;
  placed?: ReadonlySet<string>;
}) {
  const hasReceipts = useDecisionSubmissions((s) => {
    if (!sessionId) return false;
    for (const sub of Object.values(s.submissions)) {
      if (sub.decision.sessionId !== sessionId || !showsReceipt(sub.decision, sub)) continue;
      const anchor = sub.decision.anchorId;
      if (anchorId === undefined ? !anchor : (!anchor || anchor === anchorId)) return true;
    }
    return false;
  });
  if (!sessionId || !hasReceipts) return null;
  return <DecisionCardsBody sessionId={sessionId} pendingOnly={false} anchorId={anchorId} placed={placed} />;
}

/** Pending panels share the composer's width without owning its draft. */
export function PendingDecisionPanels({ sessionId }: { sessionId: string | null }) {
  const hasOpenPending = useSessionStore((s) =>
    Boolean(sessionId && s.pendingDecisions.some((d) => d.sessionId === sessionId)),
  );
  const hasSending = useDecisionSubmissions((s) =>
    Boolean(sessionId && Object.values(s.submissions).some(
      (sub) => sub.decision.sessionId === sessionId && !isSettled(sub) && sub.status === "sending",
    )),
  );
  if (!sessionId || (!hasOpenPending && !hasSending)) return null;
  return <DecisionCardsBody sessionId={sessionId} pendingOnly />;
}
