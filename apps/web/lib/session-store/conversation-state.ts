/**
 * The state a conversation is in, for the page, the phone and the terminal
 * interface: the one rule for it. The states, their order and their words are
 * generated from openprogram/state/messages/conversation_state.py, which has
 * the same rule for the command line
 * (docs/reference/design/ui/sidebar/session-status.html).
 */
import type { Text } from "../i18n/format.ts";
import { CONVERSATION_STATES } from "../net/ws/wire.generated.ts";

export type ConversationState = keyof typeof CONVERSATION_STATES;

/** The states in the order in which one speaks for a group. */
export const STATE_ORDER = Object.keys(CONVERSATION_STATES) as ConversationState[];

/** `running`: something runs in it, on any branch or in the app it is
 *  answered in (lib/chat/run/running-conversations.ts). */
export function conversationState(row: { status?: string | null; unread?: boolean; archived?: boolean }, running: boolean): ConversationState {
  if (row.archived) return "idle";
  if (row.status === "needs_input") return "needs_input";
  if (running) return "working";
  if (row.unread) return row.status === "failed" ? "failed" : "unread";
  return "idle";
}

export function stateWords(state: ConversationState, text: Text): string {
  const [en, zh] = CONVERSATION_STATES[state];
  return text(en, zh);
}

/** It waits for the user, or failed and was not looked at since. */
export const needsUser = (state: ConversationState): boolean => state === "needs_input" || state === "failed";
