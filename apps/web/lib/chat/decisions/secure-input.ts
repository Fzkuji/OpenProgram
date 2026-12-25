/**
 * The protected form's way to the Worker. What was typed is in the request's
 * body alone: not in the command, the stores of this page, its drafts or the
 * message of an error.
 */
import { useSessionStore } from "@/lib/session-store";
import type { PendingDecision } from "@/lib/session-store/types";
import type { CommandResult } from "@/lib/execution/execution-debugger";
import { WAIT_REFUSALS, type WaitAnswerCommand } from "@/lib/net/ws/wire.generated";
import { useDecisionSubmissions } from "./decision-submissions";

type Text = (en: string, zh: string) => string;

/** `open` when the form can be sent again, with why it was not taken; `over` when it is closed. */
export type SecureInputResult = { state: "filled" } | { state: "open" | "over"; message: string };

/** Why the values were not taken. An unknown code closes nothing: the Worker says when a form is over. */
export function refusalText(code: string, text: Text): { over: boolean; message: string } {
  if (!Object.hasOwn(WAIT_REFUSALS, code)) return { over: false, message: text(`Not accepted (${code}). Try again.`, `未被接受（${code}），请重试。`) };
  const { over, message, message_zh } = WAIT_REFUSALS[code as keyof typeof WAIT_REFUSALS];
  return { over, message: text(message, message_zh) };
}

export async function sendSecureInput(
  q: PendingDecision, values: Record<string, string>, text: Text,
): Promise<SecureInputResult> {
  const command: WaitAnswerCommand = {
    type: "execution.command", action: "execution.wait.answer", command_id: `web-form-${crypto.randomUUID()}`,
    execution_id: q.executionId, expected_version: q.expectedVersion,
    payload: { wait_id: q.id, generation: q.waitGeneration, answer: { status: "filled" } },
  };
  const { answer: _answer, ...payload } = command.payload;
  let response: Response;
  let body: { error?: unknown; command?: CommandResult };
  try {
    response = await fetch("/api/execution/wait/secure-input", {
      method: "POST", credentials: "same-origin", cache: "no-store", signal: AbortSignal.timeout(60_000),
      headers: { "Accept": "application/json", "Content-Type": "application/json", "X-OpenProgram-Session-Id": q.sessionId },
      body: JSON.stringify({ ...command, payload, values }),
    });
    body = await response.json().catch(() => ({})) as typeof body;
  } catch {
    // It may have arrived: the form then closes by itself with the run's next frame.
    return { state: "open", message: text(
      "It is not confirmed that this arrived. Check the page or the command before you send it again.",
      "尚未确认是否送达。重新发送之前，请先查看页面或命令。") };
  }
  if (response.ok && body.command?.status === "applied") {
    useDecisionSubmissions.getState().setSubmission(q.id, { decision: q, command, status: "answered" });
    useSessionStore.getState().dequeueDecision(q.id);
    return { state: "filled" };
  }
  const code = String(body.command?.rejection_code || body.error || `HTTP ${response.status}`);
  const refused = refusalText(code, text);
  return { state: refused.over ? "over" : "open", message: refused.message };
}
