/**
 * The protected form's way to the Worker. What was typed is in the request's
 * body alone: not in the command, the stores of this page, its drafts or the
 * message of an error.
 */
import { useSessionStore } from "@/lib/session-store";
import type { PendingDecision } from "@/lib/session-store/types";
import type { CommandResult } from "@/lib/execution/execution-debugger";
import type { WaitAnswerCommand } from "@/lib/net/ws/wire.generated";
import { useDecisionSubmissions } from "./decision-submissions";

type Text = (en: string, zh: string) => string;

/** `open` when the form can be sent again, with why it was not taken; `over` when it is closed. */
export type SecureInputResult = { state: "filled" } | { state: "open" | "over"; message: string };

/** Why the values were not taken. An unknown code closes nothing: the Worker says when a form is over. */
export function refusalText(code: string, text: Text): { over: boolean; message: string } {
  switch (code) {
    case "secure_input_incomplete":
      return { over: false, message: text("Fill in every field.", "请填写每一项。") };
    case "secure_input_too_long":
      return { over: false, message: text("One of the entries is longer than its field takes.", "有一项超过了对应输入框允许的长度。") };
    case "secure_input_not_text":
      return { over: false, message: text("An entry is one line of text.", "每一项只能是一行文字。") };
    case "secure_input_busy":
      return { over: false, message: text("The agent is using this page right now. Try again in a moment.", "Agent 正在操作这个页面，请稍后再试。") };
    case "secure_input_moved_on":
      return { over: true, message: text(
        "The page or the command has changed since the question, so nothing was filled in. The agent can ask again.",
        "提问之后页面或命令已经变化，因此没有填入任何内容。Agent 可以重新请求。") };
    case "secure_input_failed":
      return { over: true, message: text(
        "The page or the command did not take it. The agent can ask again.", "页面或命令没有接受输入。Agent 可以重新请求。") };
    case "secure_input_unavailable":
      return { over: true, message: text(
        "The run that asked has ended. Nothing was filled in.", "发出请求的运行已经结束，没有填入任何内容。") };
    case "wait_not_open": case "wait_generation": case "wait_expired": case "wait_not_found": case "not_found":
    case "stale_live_owner": case "terminal":
      return { over: true, message: text("This form is already closed.", "这个表单已经关闭。") };
    case "request_too_large":
      return { over: false, message: text("The entries are too long.", "输入的内容太长。") };
    default:
      return { over: false, message: text(`Not accepted (${code}). Try again.`, `未被接受（${code}），请重试。`) };
  }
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
