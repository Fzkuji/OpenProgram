import { forgetSystemAccessWait, rememberSystemAccessWait } from "@/lib/access/system-access-wait-state";
import { pendingExecutionReplayRequests } from "@/lib/net/execution/execution-message-recovery";
import { inReadersLanguage } from "@/lib/chat/decisions/decision-text";
import { translateText } from "@/lib/i18n";
import { useSessionStore, type PendingDecision } from "@/lib/session-store";
import { sameFor, type FrameConnection, type FrameHandlers } from "./frame";

/** A question or approval of the Worker as the composer's queue holds it. */
function decision(asked: Record<string, unknown>, sessionId: string): PendingDecision {
  const text = (value: unknown) => (typeof value === "string" && value ? value : undefined);
  return {
    id: String(asked.id),
    sessionId: String(asked.asked_in_session || asked.session_id || sessionId),
    executionId: String(asked.execution_id || ""),
    waitGeneration: Number(asked.wait_generation || 0),
    expectedVersion: Number(asked.expected_version || 0),
    kind: (asked.kind as PendingDecision["kind"]) || "ask",
    prompt: String(asked.prompt || ""),
    promptZh: text(asked.prompt_zh),
    options: Array.isArray(asked.options) ? (asked.options as string[]) : [],
    optionsZh: Array.isArray(asked.options_zh) ? (asked.options_zh as string[]) : undefined,
    multi: Boolean(asked.multi),
    allow_custom: asked.allow_custom !== false,
    detail: asked.detail ? String(asked.detail) : undefined,
    tool: asked.tool ? String(asked.tool) : undefined,
    args: (asked.args as Record<string, unknown>) || undefined,
    allowedScopes: Array.isArray(asked.allowed_scopes)
      ? asked.allowed_scopes.filter((scope): scope is string => typeof scope === "string") : undefined,
    keptRules: Array.isArray(asked.kept_rules)
      ? asked.kept_rules.filter((rule): rule is string => typeof rule === "string" && rule.trim().length > 0) : undefined,
    risk_level: (asked.risk_level as PendingDecision["risk_level"]) || undefined,
    askedBy: text(asked.asked_by),
    reason: text(asked.reason),
    reasonZh: text(asked.reason_zh),
    schema: asked.schema && typeof asked.schema === "object" ? (asked.schema as PendingDecision["schema"]) : undefined,
    questions: Array.isArray(asked.questions) ? (asked.questions as PendingDecision["questions"]) : undefined,
    ...(asked.secure_form && typeof asked.secure_form === "object"
      ? { secureForm: asked.secure_form as PendingDecision["secureForm"], expiresAt: Number(asked.expires_at) || undefined } : {}),
  };
}

/** The waits told to be over. A list read before that, or a frame that comes late, shows none of them again. */
const ended = new Set<string>();

function show(asked: PendingDecision): void {
  if (!ended.has(asked.id)) useSessionStore.getState().enqueueDecision(asked);
}

function replayExecutions(rows: Record<string, unknown>[], connection: FrameConnection): void {
  for (const request of pendingExecutionReplayRequests(rows)) {
    connection.recovery.request(request.execution_id, request.after_sequence);
  }
}

/** A question asked or ended before this connection opened has no frame of its own:
 *  reading a conversation, and connecting again, ask for the ones still open in it. */
export function readOpenQuestions(sessionId: string, connection: FrameConnection): void {
  const before = useSessionStore.getState().pendingDecisions.filter((held) => held.sessionId === sessionId);
  void fetch(`/api/questions?session_id=${encodeURIComponent(sessionId)}`, { signal: connection.signal })
    .then((reply) => (reply.ok ? reply.json() as Promise<{ questions?: unknown }> : null))
    .then((reply) => {
      if (!connection.current() || !Array.isArray(reply?.questions)) return;
      const open = reply.questions.filter((row): row is Record<string, unknown> => !!row && typeof row === "object");
      replayExecutions(open, connection);
      const store = useSessionStore.getState();
      const openIds = new Set(open.map((row) => String(row.id)));
      for (const held of before) {
        if (!openIds.has(held.id) && store.pendingDecisions.includes(held)) store.dequeueDecision(held.id);
      }
      for (const row of open) if (row.id) show(decision(row, sessionId));
    })
    .catch(() => { /* the live question frames still arrive */ });
}

/** The cards this page still holds from before the connection was lost. */
export function readHeldQuestions(connection: FrameConnection): void {
  for (const sessionId of new Set(useSessionStore.getState().pendingDecisions.map((held) => held.sessionId))) {
    readOpenQuestions(sessionId, connection);
  }
}

export const questionFrames: FrameHandlers = {
  ...sameFor(["system_access.waiting", "system_access.resolved"], (msg, connection) => {
    const d = msg.data;
    if (msg.type === "system_access.waiting" && d) {
      // Only the worker's live request may arm native setup. A
      // session_loaded/reconnect replay is a status restoration and
      // must remain passive until the owner explicitly acts.
      rememberSystemAccessWait(d, d.live === true);
      if (d.live === true && typeof d.wait_id === "string" && typeof d.session_id === "string") {
        const waitId = d.wait_id;
        const waitSessionId = d.session_id;
        void import("@/lib/desktop/attention").then(({ reportAttention }) => reportAttention({
          kind: "system_access", sessionId: waitSessionId, key: `system-access:${waitId}`,
        }));
      }
      replayExecutions([d], connection);
    } else if (msg.type === "system_access.resolved" && d) {
      forgetSystemAccessWait(d);
    }
    window.dispatchEvent(new CustomEvent("op:system-access", { detail: { type: msg.type, data: d } }));
  }),
  "question.asked": ({ data: d }, connection) => {
    if (!d?.id) return;
    const asked = decision(d, "");
    void import("@/lib/desktop/attention").then(({ reportAttention }) => reportAttention({
      kind: "needs_input", sessionId: asked.sessionId, key: `question:${asked.id}`, detail: inReadersLanguage(asked, translateText).prompt,
    }));
    replayExecutions([d], connection);
    show(asked);
  },
  // Sent once for every wait that ends, however it ends (runtime/execution/waits.py `_end`).
  ...sameFor(["question.replied", "question.rejected"], ({ data: d }) => {
    if (!d?.id) return;
    ended.add(String(d.id));
    useSessionStore.getState().dequeueDecision(String(d.id));
  }),
};
