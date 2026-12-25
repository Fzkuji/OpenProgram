/**
 * The side questions of this window's conversations and the panels that show
 * them. Asking is in side-question.ts, which is loaded with the first one.
 */
import { create } from "zustand";

import { isPrivateChat } from "@/lib/chat/private-chats";
import { translateText } from "@/lib/i18n";

export interface SideQuestion {
  id: number;
  question: string;
  answer?: string;
  /** `provider/model` that answered. */
  model?: string;
  /** Why there is no answer, to show; absent while it is waited for. */
  error?: string;
}

interface SideQuestionState {
  /** The conversations whose panel is open. */
  open: Record<string, boolean>;
  asked: Record<string, SideQuestion[]>;
  /** What is typed in the panel: it stays when the panel is closed. */
  drafts: Record<string, string>;
}

const STORED = "openprogram.side-questions";
/** Of one conversation, and conversations, the latest that stay over a reload. */
const MAX_STORED = 20;

function stored(): Record<string, SideQuestion[]> {
  try {
    const kept: unknown = JSON.parse(window.sessionStorage.getItem(STORED) ?? "{}");
    if (!kept || typeof kept !== "object") return {};
    return Object.fromEntries(Object.entries(kept).filter(([, items]) => Array.isArray(items)).map(([sessionId, items]) => [
      sessionId, (items as SideQuestion[]).map((item) => (item.answer || item.error ? item : {
        ...item, error: translateText("The page was reloaded before the answer came. Ask again.", "回答到达前页面已重新加载，请重新提问。"),
      })),
    ]));
  } catch {
    return {};
  }
}

const before = stored();

export const useSideQuestions = create<SideQuestionState>(() => ({ open: {}, asked: before, drafts: {} }));

useSideQuestions.subscribe((state, previous) => {
  if (state.asked === previous.asked) return;
  const kept = Object.entries(state.asked).filter(([id, items]) => items.length && !isPrivateChat(id))
    .slice(-MAX_STORED).map(([id, items]) => [id, items.slice(-MAX_STORED)]);
  try {
    if (kept.length) window.sessionStorage.setItem(STORED, JSON.stringify(Object.fromEntries(kept)));
    else window.sessionStorage.removeItem(STORED);
  } catch { /* they stay until the page is reloaded */ }
});

let nextId = Math.max(0, ...Object.values(before).flat().map((item) => item.id)) + 1;

export const nextQuestionId = (): number => nextId++;

export const isWaiting = (item: SideQuestion) => !item.answer && !item.error;

export function setSideQuestionsOpen(sessionId: string, open: boolean): void {
  useSideQuestions.setState((state) => ({ open: { ...state.open, [sessionId]: open } }));
}

export function toggleSideQuestions(sessionId: string): void {
  setSideQuestionsOpen(sessionId, !useSideQuestions.getState().open[sessionId]);
}

export function clearSideQuestions(sessionId: string): void {
  useSideQuestions.setState((state) => ({ asked: { ...state.asked, [sessionId]: [] } }));
}

export function setSideQuestionDraft(sessionId: string, draft: string): void {
  useSideQuestions.setState((state) => ({ drafts: { ...state.drafts, [sessionId]: draft } }));
}

/** Ends the request of a question; set by side-question.ts, without which none waits. */
let stop: (sessionId: string, id: number) => void = () => {};
export const stopWaitingWith = (ends: typeof stop): void => { stop = ends; };

/** The conversation is gone: so is what was asked beside it. */
export function forgetSideQuestions(sessionId: string): void {
  const without = <T,>(of: Record<string, T>): Record<string, T> => {
    if (!(sessionId in of)) return of;
    const { [sessionId]: _gone, ...rest } = of;
    return rest;
  };
  for (const item of useSideQuestions.getState().asked[sessionId] ?? []) if (isWaiting(item)) stop(sessionId, item.id);
  useSideQuestions.setState((state) => ({
    open: without(state.open), asked: without(state.asked), drafts: without(state.drafts),
  }));
}
