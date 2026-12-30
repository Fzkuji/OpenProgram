"use client";

import { useState } from "react";
import { useSessionStore, type PendingDecision } from "@/lib/session-store";
import { submittedAnswer, useDecisionSubmissions, type DecisionSubmission } from "@/lib/chat/decisions/decision-submissions";
import { isSettled, showsReceipt } from "@/lib/chat/decisions/decision-receipts";
import { useTranslation } from "@/lib/i18n";
import { AnswerSummary } from "../../composer/modes/question/answer-summary";
import type { ApprovalQueueNav } from "../../composer/modes/question/question-mode";
import { shellPart } from "@/components/shell-part";

const QuestionMode = shellPart(() => import("../../composer/modes/question/question-mode").then((m) => m.QuestionMode));
const SecureForm = shellPart(() => import("../../composer/modes/question/secure-form").then((m) => m.SecureForm));

// Match the lifetime of session receipts: switching panes or answering a later
// parallel question must not change the order in which cards first appeared.
const firstSeen = new Map<string, number>();
function displayOrder(decision: PendingDecision): number {
  const key = JSON.stringify([decision.sessionId, decision.id]);
  if (!firstSeen.has(key)) firstSeen.set(key, firstSeen.size);
  return firstSeen.get(key)!;
}

export interface ApprovalQueueCursor {
  sessionId: string | null;
  activeId: string | null;
  knownIds: readonly string[];
}

function sameIdList(a: readonly string[], b: readonly string[]): boolean {
  if (a.length !== b.length) return false;
  for (let i = 0; i < a.length; i += 1) if (a[i] !== b[i]) return false;
  return true;
}

/** Re-anchor the active approval card whenever approvals arrive or resolve so
 *  newly appended approvals never hijack the card under the user's cursor, and
 *  stale indices reset whenever the queue drops to 0 or 1 item. */
export function reconcileApprovalQueue(
  prev: ApprovalQueueCursor,
  sessionId: string | null,
  currentIds: readonly string[],
): ApprovalQueueCursor {
  if (currentIds.length === 0) {
    return prev.sessionId === sessionId && prev.activeId === null && prev.knownIds.length === 0
      ? prev
      : { sessionId, activeId: null, knownIds: [] };
  }
  if (currentIds.length === 1 || prev.sessionId !== sessionId) {
    const nextActive = currentIds[0];
    return prev.sessionId === sessionId && prev.activeId === nextActive && sameIdList(prev.knownIds, currentIds)
      ? prev
      : { sessionId, activeId: nextActive, knownIds: currentIds };
  }
  if (prev.activeId && currentIds.includes(prev.activeId)) {
    return sameIdList(prev.knownIds, currentIds)
      ? prev
      : { sessionId, activeId: prev.activeId, knownIds: currentIds };
  }
  const currentSet = new Set(currentIds);
  const oldIdx = prev.activeId ? prev.knownIds.indexOf(prev.activeId) : -1;
  let nextActive: string | null = null;
  if (oldIdx >= 0) {
    for (let i = oldIdx + 1; i < prev.knownIds.length; i += 1) {
      if (currentSet.has(prev.knownIds[i])) {
        nextActive = prev.knownIds[i];
        break;
      }
    }
    if (!nextActive) {
      for (let i = oldIdx - 1; i >= 0; i -= 1) {
        if (currentSet.has(prev.knownIds[i])) {
          nextActive = prev.knownIds[i];
          break;
        }
      }
    }
  }
  return { sessionId, activeId: nextActive ?? currentIds[0], knownIds: currentIds };
}

function DecisionOutput({ decision, submission, queue }: {
  decision: PendingDecision;
  submission?: DecisionSubmission;
  queue?: ApprovalQueueNav;
}) {
  const { text } = useTranslation();
  const dequeue = useSessionStore((s) => s.dequeueDecision);
  const status = submission?.status;
  const terminal = status === "answered" || status === "declined" || status === "closed";
  const payload = submission?.command.payload;
  const answer = submittedAnswer(submission);
  const reason = payload && "reason" in payload ? payload.reason : undefined;
  return (
    <section
      className="my-3 w-full min-w-0 shrink-0 overflow-hidden rounded-xl border border-(--border) bg-(--bg-primary) text-text-primary shadow-sm"
      data-decision-output={decision.id}
      data-decision-status={status ?? "open"}
      data-session-id={decision.sessionId}
      aria-label={text("User decision", "用户决定")}
    >
      {terminal ? (
        <div className="flex flex-col gap-3 p-4 text-fs-base leading-normal">
          <AnswerSummary decision={decision} answer={answer} />
          {typeof reason === "string" && reason && (
            <div className="flex flex-col gap-1 whitespace-pre-wrap [overflow-wrap:anywhere]">
              <span className="text-text-secondary">{text("You said", "你说")}</span>{reason}
            </div>
          )}
          {submission?.error && <div role="alert">{submission.error}</div>}
          <div role="status" className="text-text-secondary">
            {status === "answered" ? (decision.kind === "secure_input"
              ? text("Filled in; not kept anywhere", "已填入，未在任何地方保存") : text("Answer confirmed", "回答已确认"))
              : status === "declined" ? (typeof reason === "string" && reason
                ? text("Sent to the agent", "已交给 agent") : text("Declined", "已拒绝"))
              : text("Request closed; answer not confirmed", "请求已关闭，回答未确认")}
          </div>
        </div>
      ) : decision.kind === "secure_input" ? <SecureForm decision={decision} onResolve={dequeue} />
        : <QuestionMode decision={decision} onResolve={dequeue} queue={queue} />}
    </section>
  );
}

/** Session-owned output, separate from the chat draft and its submit action. */
export function DecisionCardsBody({ sessionId, pendingOnly, anchorId }: {
  sessionId: string | null;
  pendingOnly: boolean;
  anchorId?: string;
  placed?: ReadonlySet<string>;
}) {
  const pending = useSessionStore((s) => s.pendingDecisions);
  const submissions = useDecisionSubmissions((s) => s.submissions);
  const [approvalCursor, setApprovalCursor] = useState<ApprovalQueueCursor>({
    sessionId,
    activeId: null,
    knownIds: [],
  });
  if (!sessionId) return null;
  const decisions = new Map<string, PendingDecision>();
  for (const submission of Object.values(submissions)) {
    if (submission.decision.sessionId === sessionId) {
      decisions.set(submission.decision.id, submission.decision);
    }
  }
  for (const decision of pending) {
    if (decision.sessionId === sessionId) decisions.set(decision.id, decision);
  }
  const ordered = Array.from(decisions.values());
  ordered.forEach(displayOrder);
  ordered.sort((a, b) => displayOrder(a) - displayOrder(b));
  const visible = ordered.filter(decision => {
    const submission = submissions[decision.id];
    if (pendingOnly) {
      return !isSettled(submission)
        && (pending.some((p) => p.id === decision.id) || submission?.status === "sending");
    }
    if (!showsReceipt(decision, submission)) return false;
    const anchor = decision.anchorId ?? submission?.decision.anchorId;
    return anchorId !== undefined ? anchor === anchorId : !anchor;
  });

  if (pendingOnly) {
    const openApprovals = visible.filter((d) => d.kind === "approval");
    const openIds = openApprovals.map((d) => d.id);
    const reconciled = reconcileApprovalQueue(approvalCursor, sessionId, openIds);
    if (reconciled !== approvalCursor) {
      setApprovalCursor(reconciled);
    }
    if (openApprovals.length > 1) {
      const foundIndex = reconciled.activeId
        ? openApprovals.findIndex((d) => d.id === reconciled.activeId)
        : 0;
      const activeIndex = foundIndex >= 0 ? foundIndex : 0;
      const activeApproval = openApprovals[activeIndex];
      const queue: ApprovalQueueNav = {
        index: activeIndex,
        total: openApprovals.length,
        onPrev: () => {
          const prev = Math.max(0, activeIndex - 1);
          setApprovalCursor({ sessionId, activeId: openApprovals[prev].id, knownIds: openIds });
        },
        onNext: () => {
          const next = Math.min(openApprovals.length - 1, activeIndex + 1);
          setApprovalCursor({ sessionId, activeId: openApprovals[next].id, knownIds: openIds });
        },
      };
      let approvalEmitted = false;
      return <>{visible.map((decision) => {
        if (decision.kind === "approval") {
          if (approvalEmitted) return null;
          approvalEmitted = true;
          return (
            <DecisionOutput
              key={activeApproval.id}
              decision={activeApproval}
              submission={submissions[activeApproval.id]}
              queue={queue}
            />
          );
        }
        return <DecisionOutput key={decision.id} decision={decision} submission={submissions[decision.id]} />;
      })}</>;
    }
  }

  return <>{visible.map((decision) => (
    <DecisionOutput key={decision.id} decision={decision} submission={submissions[decision.id]} />
  ))}</>;
}
