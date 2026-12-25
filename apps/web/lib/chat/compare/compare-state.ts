/**
 * What is chosen for the comparison of a chat's next message, and what the
 * page read of comparisons that were sent. What is done with them is in
 * compare-models.ts, which is loaded when models are compared.
 */
import { create } from "zustand";

import type { CompareOptions, CompareRequest, Comparison } from "./comparison-facts.ts";

export interface CompareSetup {
  request: CompareRequest;
  /** Null until the Worker said which models there are. */
  options: CompareOptions | null;
  /** Why there are none, to show with a way to ask again. */
  error?: string;
}

interface CompareState {
  setups: Record<string, CompareSetup>;
  /** By the id of the first column's message. */
  states: Record<string, { sessionId: string; comparison: Comparison }>;
  /** The comparisons a person opened or folded, by the message shown. */
  shown: Record<string, boolean>;
}

export const useCompare = create<CompareState>(() => ({ setups: {}, states: {}, shown: {} }));

export function closeCompare(chat: string): void {
  useCompare.setState((state) => {
    const { [chat]: _gone, ...setups } = state.setups;
    return { setups };
  });
}

/** compare-models.ts, once it is there: before that nothing is chosen. */
let code: typeof import("./compare-models") | null = null;
export const compareCode = () => code;
export const loadCompareCode = () => import("./compare-models").then((models) => { code = models; return models; });

/** Choose models for the next message of `chat`, or no longer; `keep` leaves an open choice open. */
export function toggleCompare(chat: string, keep = false): void {
  if (!useCompare.getState().setups[chat]) void loadCompareCode().then((models) => models.openCompare(chat));
  else if (!keep) closeCompare(chat);
}

/** The comparison the next message of `chat` carries, if one is chosen. */
export function chosenComparison(chat: string | null): CompareRequest | undefined {
  return chat ? useCompare.getState().setups[chat]?.request : undefined;
}

/** Which reply was taken over: as last read, else as the message's row says.
 *  Null when none was, undefined while that is not known. */
export function takenOf(state: Pick<CompareState, "states">, compare: { id: string; taken?: number }): number | null | undefined {
  const held = state.states[compare.id]?.comparison;
  return held ? held.taken ?? null : compare.taken;
}

export function showComparison(messageId: string, shown: boolean): void {
  useCompare.setState((state) => ({ shown: { ...state.shown, [messageId]: shown } }));
}

/** The conversation is gone: so is what was chosen and read for it. */
export function forgetComparisons(sessionId: string): void {
  closeCompare(sessionId);
  useCompare.setState((state) => ({
    states: Object.fromEntries(Object.entries(state.states).filter(([, held]) => held.sessionId !== sessionId)),
  }));
}
