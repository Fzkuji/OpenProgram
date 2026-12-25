/**
 * Side questions: asked about a conversation while its turn runs, answered by
 * one model request and kept only in this terminal
 * (openprogram/runtime/conversation/turn_runtime/side_question.py).
 */
import { randomUUID } from 'node:crypto';
import { useRef, useState } from 'react';
import { switchCause } from '../../../../web/lib/models/auto-model.ts';
import { askWorker } from '../../commands/controlRequests.js';
import type { BackendClient } from '../../ws/client.js';
import { tr } from '../../i18n.js';

export interface SideQuestion {
  id: number;
  question: string;
  answer?: string;
  /** `provider/model` that answered. */
  model?: string;
  error?: string;
}

/** As the Worker takes it. */
const MAX_QUESTION_CHARS = 8000;
const WAIT_MS = 190_000;
const EARLIER = 6;

/** `failure` is the model asked last and what stopped it, of a `failed` one. */
export function sideQuestionError(code: string | undefined, failure?: { model?: string; error_reason?: string }): string {
  if (code === 'failed' && failure?.model && failure.error_reason) {
    return tr(`No answer: ${switchCause(failure.error_reason, failure.model.slice(failure.model.indexOf('/') + 1), (en) => en)}.`, `没有回答：${switchCause(failure.error_reason, failure.model.slice(failure.model.indexOf('/') + 1), (en) => en)}。`);
  }
  switch (code) {
    case 'stopped': return tr('Stopped before the answer came.', '在得到回答之前已停止。');
    case 'no_conversation': return tr('There is nothing in this conversation to ask about yet.', '此会话中还没有可以提问的内容。');
    case 'no_model': return tr('No model is available. Choose one with /model first.', '没有可用的模型。请先用 /model 选择。');
    case 'too_long': return tr('The question is too long.', '问题过长。');
    case 'timeout': return tr('The model did not answer in time.', '模型没有及时响应。');
    case 'disconnected': return tr('Not connected to OpenProgram.', '未连接到 OpenProgram。');
    case 'forbidden': return tr('You may not write in this conversation.', '你无权在此会话中写入。');
    default: return tr('The model gave no answer. Ask again.', '模型没有给出回答。请重新提问。');
  }
}

/** `onAnswer` is told of each question that has its answer or failed. */
export function useSideQuestions(client: BackendClient, onAnswer: (sessionId: string, row: SideQuestion) => void) {
  const [asked, setAsked] = useState<Record<string, SideQuestion[]>>({});
  const held = useRef(asked);
  const told = useRef(onAnswer);
  told.current = onAnswer;
  const nextId = useRef(1);
  /** Names this terminal's questions to the Worker. */
  const names = useRef(randomUUID());
  /** What is typed in the panel: it stays when the panel is closed, or a request of the turn takes its place. */
  const drafts = useRef<Record<string, string>>({});
  const change = (sessionId: string, update: (rows: SideQuestion[]) => SideQuestion[]) => {
    held.current = { ...held.current, [sessionId]: update(held.current[sessionId] ?? []) };
    setAsked(held.current);
  };
  const of = (sessionId: string | undefined): SideQuestion[] => (sessionId ? asked[sessionId] ?? [] : []);
  const isWaiting = (sessionId: string) => (held.current[sessionId] ?? []).some((row) => !row.answer && !row.error);

  /** False when there is nothing to ask, or an answer is still awaited. */
  const ask = (sessionId: string, text: string): boolean => {
    const question = text.trim();
    if (!question || isWaiting(sessionId)) return false;
    const earlier = (held.current[sessionId] ?? []).flatMap((row) => (row.answer ? [{ question: row.question, answer: row.answer }] : []))
      .slice(-EARLIER);
    const id = nextId.current++;
    const tooLong = question.length > MAX_QUESTION_CHARS;
    change(sessionId, (rows) => [...rows, { id, question, ...(tooLong ? { error: sideQuestionError('too_long') } : {}) }]);
    if (tooLong) return true;
    void askWorker<{ text?: string; model?: string; error_code?: string; error_reason?: string }>(
      client, { action: 'side_question', session_id: sessionId, question, earlier, question_id: `${names.current}-${id}` },
      'side_question_answer', WAIT_MS,
    ).then((reply) => {
      // One that was stopped has its line already.
      if (!held.current[sessionId]?.some((row) => row.id === id && !row.answer && !row.error)) return;
      const fields = !reply.ok ? { error: sideQuestionError(reply.code === 'refused' ? reply.reason : reply.code) }
        : reply.data.text ? { answer: reply.data.text, model: reply.data.model }
          : { error: sideQuestionError(reply.data.error_code, reply.data) };
      change(sessionId, (rows) => rows.map((row) => (row.id === id ? { ...row, ...fields } : row)));
      told.current(sessionId, { id, question, ...fields });
    });
    return true;
  };
  /** End the request of the question that is waited for. */
  const stop = (sessionId: string): void => {
    const row = held.current[sessionId]?.find((item) => !item.answer && !item.error);
    if (!row) return;
    change(sessionId, (rows) => rows.map((item) => (item.id === row.id ? { ...item, error: sideQuestionError('stopped') } : item)));
    client.send({ action: 'side_question', session_id: sessionId, stop: `${names.current}-${row.id}` });
  };
  /** Ask the last question again, when it has no answer, in its own place. */
  const askAgain = (sessionId: string): boolean => {
    const last = held.current[sessionId]?.at(-1);
    if (!last?.error) return false;
    change(sessionId, (rows) => rows.filter((item) => item.id !== last.id));
    return ask(sessionId, last.question);
  };
  return {
    of, ask, isWaiting, stop, askAgain,
    /** Removes what was asked; not while an answer is awaited. */
    clear: (sessionId: string) => { if (!isWaiting(sessionId)) change(sessionId, () => []); },
    draft: (sessionId: string) => drafts.current[sessionId] ?? '',
    keepDraft: (sessionId: string, text: string) => { drafts.current[sessionId] = text; },
  };
}
