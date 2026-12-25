/**
 * question.asked frame → PendingDecision, and the answer/reject WS
 * payloads. Pure functions so the contract (kept in lock-step with the
 * web composer, apps/web/lib/use-ws.ts + question-mode.tsx) is unit-testable
 * without an Ink render. useOpenQuestions and QuestionPicker both route
 * through these so there's one definition of the wire shape.
 */
import type { QuestionAsked, WaitAnswerCommand, WaitDeclineCommand } from '../../ws/wire.generated.js';
import type { BackendClient } from '../../ws/client.js';
import { errorText, workerJson } from '../../utils/workerApi.js';
import type { PendingDecision } from './types.js';
import { tr } from '../../i18n.js';

/** Map a question.asked frame's `data` to a PendingDecision, or null if
 *  it carries no id (malformed). Mirrors use-ws.ts's enqueue mapping. */
export function decisionFromFrame(
  data: QuestionAsked | undefined,
): PendingDecision | null {
  if (!data?.id) return null;
  // The Worker words an approval in both languages (permissions/approvals/card_text.py).
  const said = (en: unknown, zh: unknown) => tr(String(en ?? ''), String(zh || (en ?? '')));
  return {
    id: String(data.id),
    executionId: String(data.execution_id ?? ''),
    waitGeneration: Number(data.wait_generation ?? 0),
    expectedVersion: Number(data.expected_version ?? 0),
    kind: (data.kind as PendingDecision['kind']) || 'ask',
    prompt: said(data.prompt, data.prompt_zh),
    options: Array.isArray(data.options) ? data.options.map(String) : [],
    multi: Boolean(data.multi),
    allow_custom: data.allow_custom !== false,
    detail: data.detail ? String(data.detail) : undefined,
    tool: data.tool ? String(data.tool) : undefined,
    args: (data.args as Record<string, unknown>) || undefined,
    ...(Array.isArray(data.allowed_scopes) ? { scopes: data.allowed_scopes.map(String) } : {}),
    ...(data.reason ? { reason: said(data.reason, data.reason_zh) } : {}),
    askedBy: data.asked_by || undefined,
    schema:
      data.schema && Object.keys(data.schema).length
        ? (data.schema as PendingDecision['schema'])
        : undefined,
    questions: Array.isArray(data.questions)
      ? (data.questions as PendingDecision['questions'])
      : undefined,
    ...(data.secure_form ? { secureForm: data.secure_form } : {}),
  };
}

/** Enqueue with id-dedupe: a reconnect replay re-sends question.asked, with the version an answer has to name now. */
export function enqueueDecision(
  queue: PendingDecision[],
  decision: PendingDecision,
): PendingDecision[] {
  const held = queue.find((p) => p.id === decision.id);
  if (!held) return [...queue, decision];
  return held.expectedVersion === decision.expectedVersion && held.waitGeneration === decision.waitGeneration
    ? queue : queue.map((p) => (p === held ? decision : p));
}

/** The answer that allows an approval. The Worker takes this form only
 *  (`DurableWaitStore._validate_answer`), and a scope the request offers:
 *  `session` holds for the conversation, `always` for the project. */
export const approve = (scope: string): { answer: string; scope: string } => ({ answer: 'approve', scope });

/** The WS reply for an answered question. */
export function replyAction(
  decision: PendingDecision, answer: unknown,
): WaitAnswerCommand {
  return {
    type: 'execution.command', action: 'execution.wait.answer',
    command_id: `tui-wait-${Math.random().toString(36).slice(2)}`,
    execution_id: decision.executionId, expected_version: decision.expectedVersion,
    payload: { wait_id: decision.id, generation: decision.waitGeneration, answer },
  };
}

/** The WS reject for a declined question. */
export function rejectAction(decision: PendingDecision, reason?: string): WaitDeclineCommand {
  return {
    type: 'execution.command', action: 'execution.wait.decline',
    command_id: `tui-wait-${Math.random().toString(36).slice(2)}`,
    execution_id: decision.executionId, expected_version: decision.expectedVersion,
    payload: { wait_id: decision.id, generation: decision.waitGeneration, reason: reason || undefined },
  };
}

export type AnswerCommand = WaitAnswerCommand | WaitDeclineCommand;
/** What the pickers send an answer with. */
export interface Answering {
  send: (command: AnswerCommand) => void;
  /** Writes a line of the terminal's own into the conversation. */
  say?: (text: string) => void;
}

/** How long the Worker's receipt of an answer is waited for. */
const RECEIPT_MS = 60_000;

/**
 * Send an answer, whose card is gone by now. When the Worker refuses it, the
 * request is still open and its turn goes on waiting: `reopen` gets it at its
 * current version. One that ended meanwhile is only told.
 */
export function sendAnswer(
  client: Pick<BackendClient, 'send' | 'on'>, decision: PendingDecision, sessionId: string | undefined,
  command: AnswerCommand, reopen: (decision: PendingDecision) => void, say: (text: string) => void,
): void {
  const off = client.on((frame) => {
    if (frame.type !== 'execution.command.updated') return;
    const receipt = frame.command ?? frame.data?.command;
    if (receipt?.command_id !== command.command_id) return;
    if (receipt.status !== 'rejected') {
      if (receipt.status === 'applied') stop();
      return;
    }
    stop();
    workerJson<{ questions: QuestionAsked[] }>(`/api/questions${sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : ''}`).then(
      ({ questions }) => {
        const open = decisionFromFrame(questions.find((one) => one.id === decision.id));
        if (!open) { say(tr('The request has ended. Your answer was not taken.', '请求已结束，你的回答未被采用。')); return; }
        say(tr('OpenProgram did not take the answer. Look at the request and answer again.', 'OpenProgram 未接受该回答。请查看请求后重新回答。'));
        reopen(open);
      },
      (error) => {
        say(tr(`OpenProgram did not take the answer (${errorText(error)}). Answer again.`, `OpenProgram 未接受该回答（${errorText(error)}）。请重新回答。`));
        reopen(decision);
      },
    );
  });
  const timer = setTimeout(stop, RECEIPT_MS);
  timer.unref?.();
  function stop() { off(); clearTimeout(timer); }
  client.send(command);
}
