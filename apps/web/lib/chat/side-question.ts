/**
 * Side questions: asked about a conversation while its turn runs, answered
 * by one model request, and kept only in this window: until it closes, also
 * over a reload. Those of a private chat are not stored. The conversation
 * and its running turn never see them
 * (openprogram/runtime/conversation/turn_runtime/side_question.py). What was
 * asked, and which panels are open, is in side-question-state.ts; this is
 * loaded with the first question.
 */
import { switchCause } from "@/lib/models/auto-model";
import { getSocket } from "@/lib/net/ws/socket";
import { wsRequest } from "@/lib/net/ws/ws-request";
import { translateText } from "@/lib/i18n";
import { isWaiting, nextQuestionId, stopWaitingWith, useSideQuestions, type SideQuestion } from "./side-question-state";

/** As the Worker takes it. */
export const MAX_QUESTION_CHARS = 8000;
const WAIT_MS = 190_000;
/** Names this page's questions to the Worker, which answers for every window over its own connection. */
const PAGE = Math.random().toString(36).slice(2);
/** Only one that is waited for: an answer that comes after a stop is not shown. */
function settle(sessionId: string, id: number, fields: Partial<SideQuestion>): void {
  useSideQuestions.setState((state) => (state.asked[sessionId]?.some((item) => item.id === id && isWaiting(item)) ? {
    asked: {
      ...state.asked,
      [sessionId]: state.asked[sessionId]!.map((item) => (item.id === id ? { ...item, ...fields } : item)),
    },
  } : state));
}

/** End the request of a question that is waited for. */
export function stopSideQuestion(sessionId: string, id: number): void {
  if (!useSideQuestions.getState().asked[sessionId]?.some((item) => item.id === id && isWaiting(item))) return;
  settle(sessionId, id, { error: sideQuestionError("stopped") });
  const socket = getSocket();
  if (socket?.readyState === WebSocket.OPEN) {
    socket.send(JSON.stringify({ action: "side_question", session_id: sessionId, stop: `${PAGE}-${id}` }));
  }
}

stopWaitingWith(stopSideQuestion);

/** Ask a question again that has no answer, in place of the failed one. */
export function askSideQuestionAgain(sessionId: string, id: number): void {
  const failed = useSideQuestions.getState().asked[sessionId]?.find((item) => item.id === id && item.error);
  if (!failed) return;
  useSideQuestions.setState((state) => ({
    asked: { ...state.asked, [sessionId]: state.asked[sessionId]!.filter((item) => item.id !== id) },
  }));
  askSideQuestion(sessionId, failed.question);
}

/** `failure` is the model asked last and what stopped it, of a `failed` one. */
export function sideQuestionError(code: string | undefined, failure?: { model?: string; error_reason?: string }): string {
  if (code === "failed" && failure?.model && failure.error_reason) {
    const name = failure.model.slice(failure.model.indexOf("/") + 1);
    const cause = switchCause(failure.error_reason, name, translateText);
    return translateText(`No answer: ${cause}.`, `没有回答：${cause}。`);
  }
  switch (code) {
    case "stopped": return translateText("Stopped before the answer came.", "已在回答前停止。");
    case "no_conversation": return translateText("There is nothing in this conversation to ask about yet.", "这个对话还没有可以询问的内容。");
    case "no_model": return translateText("No model is available. Choose one for this conversation first.", "没有可用的模型，请先为这个对话选择模型。");
    case "too_long": return translateText("The question is too long.", "问题太长。");
    case "timeout": return translateText("The model did not answer in time.", "模型没有在时限内回答。");
    case "disconnected": return translateText("Not connected to OpenProgram.", "没有连接到 OpenProgram。");
    case "forbidden": return translateText("You may not write in this conversation.", "你没有在这个对话里提问的权限。");
    default: return translateText("The model gave no answer. Try again.", "模型没有给出回答，请重试。");
  }
}

/** Ask, with the panel open. False when there is nothing to ask. */
export function askSideQuestion(sessionId: string, text: string): boolean {
  const question = text.trim();
  if (!question || !sessionId) return false;
  const earlier = (useSideQuestions.getState().asked[sessionId] ?? [])
    .filter((item) => item.answer)
    .slice(-6)
    .map(({ question: q, answer }) => ({ question: q, answer }));
  const id = nextQuestionId();
  useSideQuestions.setState((state) => ({
    open: { ...state.open, [sessionId]: true },
    asked: { ...state.asked, [sessionId]: [...(state.asked[sessionId] ?? []), { id, question }] },
  }));
  if (question.length > MAX_QUESTION_CHARS) {
    settle(sessionId, id, { error: sideQuestionError("too_long") });
    return true;
  }
  void wsRequest<{ text?: string; model?: string; error_code?: string; error_reason?: string }>(
    "side_question", { session_id: sessionId, question, earlier, question_id: `${PAGE}-${id}` }, "side_question_answer", { requestId: true }, WAIT_MS,
  ).then((reply) => {
    settle(sessionId, id, reply?.text
      ? { answer: reply.text, ...(reply.model ? { model: reply.model } : {}) }
      : { error: sideQuestionError(reply ? reply.error_code : "disconnected", reply ?? undefined) });
  }).catch(() => settle(sessionId, id, { error: sideQuestionError(undefined) }));
  return true;
}
