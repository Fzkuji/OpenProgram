/** How the transcript names a reply that was cut off, and finds the reply to a message. */
/** What the transcript says under a reply that was cut off (the web's words). */
import { tr } from '../../i18n.js';

export const REPLY_INTERRUPTED = () => tr('This reply was interrupted.', '此回复已中断。');

/** Execution states in which a reply without a running turn is not finished. */
const CUT_OFF = new Set(['interrupted', 'paused', 'reconciliation_required']);

export function isCutOff(status: unknown): boolean {
  return typeof status === 'string' && CUT_OFF.has(status);
}

/** The id of the reply to a user message (`<user_msg_id>_reply`). */
export function replyIdOf(msgId: unknown): string | undefined {
  return typeof msgId === 'string' && msgId ? `${msgId}_reply` : undefined;
}
