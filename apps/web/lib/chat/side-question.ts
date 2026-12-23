/**
 * Side questions: asked about a conversation while its turn runs, answered
 * by one model request, and kept only in this window. The conversation and
 * its running turn never see them
 * (openprogram/runtime/conversation/turn_runtime/side_question.py).
 */
import { create } from "zustand";

import { wsRequest } from "@/lib/net/ws/ws-request";
import { translateText } from "@/lib/i18n";

export interface SideQuestion {
  id: number;
  question: string;
  answer?: string;
  /** Why there is no answer, to show; absent while it is waited for. */
  error?: string;
}

interface SideQuestionState {
  /** The conversations whose panel is open. */
  open: Record<string, boolean>;
  asked: Record<string, SideQuestion[]>;
}

export const useSideQuestions = create<SideQuestionState>(() => ({ open: {}, asked: {} }));

/** As the Worker takes it. */
export const MAX_QUESTION_CHARS = 8000;
const WAIT_MS = 190_000;
let nextId = 1;

export function setSideQuestionsOpen(sessionId: string, open: boolean): void {
  useSideQuestions.setState((state) => ({ open: { ...state.open, [sessionId]: open } }));
}

export function toggleSideQuestions(sessionId: string): void {
  setSideQuestionsOpen(sessionId, !useSideQuestions.getState().open[sessionId]);
}

export function clearSideQuestions(sessionId: string): void {
  useSideQuestions.setState((state) => ({ asked: { ...state.asked, [sessionId]: [] } }));
}

function settle(sessionId: string, id: number, fields: Partial<SideQuestion>): void {
  useSideQuestions.setState((state) => ({
    asked: {
      ...state.asked,
      [sessionId]: (state.asked[sessionId] ?? []).map((item) => (item.id === id ? { ...item, ...fields } : item)),
    },
  }));
}

export function sideQuestionError(code: string | undefined): string {
  switch (code) {
    case "no_conversation": return translateText("There is nothing in this conversation to ask about yet.", "这个会话还没有可以询问的内容。");
    case "no_model": return translateText("No model is available. Choose one for this conversation first.", "没有可用的模型，请先为这个会话选择模型。");
    case "too_long": return translateText("The question is too long.", "问题太长。");
    case "timeout": return translateText("The model did not answer in time.", "模型没有在时限内回答。");
    case "disconnected": return translateText("Not connected to OpenProgram.", "没有连接到 OpenProgram。");
    case "forbidden": return translateText("You may not write in this conversation.", "你没有在这个会话里提问的权限。");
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
  const id = nextId++;
  useSideQuestions.setState((state) => ({
    open: { ...state.open, [sessionId]: true },
    asked: { ...state.asked, [sessionId]: [...(state.asked[sessionId] ?? []), { id, question }] },
  }));
  if (question.length > MAX_QUESTION_CHARS) {
    settle(sessionId, id, { error: sideQuestionError("too_long") });
    return true;
  }
  void wsRequest<{ text?: string; error_code?: string }>(
    "side_question", { session_id: sessionId, question, earlier }, "side_question_answer", { requestId: true }, WAIT_MS,
  ).then((reply) => {
    settle(sessionId, id, reply?.text
      ? { answer: reply.text }
      : { error: sideQuestionError(reply ? reply.error_code : "disconnected") });
  }).catch(() => settle(sessionId, id, { error: sideQuestionError(undefined) }));
  return true;
}
