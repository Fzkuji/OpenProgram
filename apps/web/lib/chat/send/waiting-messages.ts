/**
 * The messages the Worker keeps until their turn, per conversation.
 *
 * The list is the Worker's: every client shows the same one. Each change of it
 * arrives whole (`waiting_messages`, and with a read of the conversation in
 * `session_loaded`) under a `revision` that only grows, so an older frame that
 * arrives late changes nothing. What this page asks to change is answered the
 * same way. A message the Worker does not have yet is in the send queue
 * (send-queue.ts).
 */
import { create } from "zustand";

import { translateText } from "@/lib/i18n";
import type { WaitingMessage, WaitingMessageCommand, WaitingMessages } from "@/lib/net/ws/wire.generated";
import { wsRequest } from "@/lib/net/ws/ws-request";

const NONE: WaitingMessage[] = [];

interface WaitingState {
  lists: Record<string, { revision: number; messages: WaitingMessage[] }>;
}

export const useWaitingMessages = create<WaitingState>(() => ({ lists: {} }));

/** Non-reactive read; as a selector, `waitingIn(sid)(state)`. */
export const waitingIn = (sessionId: string | null) => (state: WaitingState): WaitingMessage[] =>
  (sessionId ? state.lists[sessionId]?.messages : undefined) ?? NONE;

/** Take a list the Worker sent. False when a newer one is shown. */
export function applyWaitingMessages(sessionId: unknown, list: unknown): boolean {
  const { revision, messages } = (list ?? {}) as Partial<WaitingMessages>;
  if (typeof sessionId !== "string" || !sessionId || typeof revision !== "number" || !Array.isArray(messages)) return false;
  const held = useWaitingMessages.getState().lists[sessionId];
  if (held && held.revision >= revision) return false;
  useWaitingMessages.setState((s) => ({ lists: { ...s.lists, [sessionId]: { revision, messages } } }));
  return true;
}

export function forgetWaitingMessages(sessionIds: readonly string[]): void {
  useWaitingMessages.setState((s) => {
    const lists = { ...s.lists };
    for (const id of sessionIds) delete lists[id];
    return { lists };
  });
}

type Change = Omit<WaitingMessageCommand, "action" | "session_id" | "id" | "request_id">;

/** Ask for one change of a waiting message. The answer is null when it was
 *  made, else why it was not. */
export async function changeWaitingMessage(
  sessionId: string, id: string, change: Change,
): Promise<{ code: string; error: string } | null> {
  const answer = await wsRequest<WaitingMessages>(
    "waiting_message", { session_id: sessionId, id, ...change }, "waiting_messages", { requestId: true },
  );
  if (!answer) {
    return { code: "", error: translateText("Not connected. Try again when the connection is back.", "未连接。请在连接恢复后重试。") };
  }
  const refused = answer as { code?: string; error_code?: string; error?: string };
  applyWaitingMessages(sessionId, answer);
  const code = refused.code ?? refused.error_code;
  return code ? { code, error: refused.error || code } : null;
}
