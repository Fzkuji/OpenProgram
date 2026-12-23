/**
 * The turn on screen compared with the transcript a `load_session` reply
 * carries.
 *
 * Frames sent while the socket was closed are lost, the end of a turn among
 * them. The reply names the conversation's running turn (`run_task`) or none,
 * and its rows are plain text: the turn on screen still has the tool calls
 * and the thinking, the stored row the text that was missed.
 */
import type { Turn, TurnBlock } from '../../components/Turn.js';

/** What the transcript says under a reply that was cut off (the web's words). */
export const REPLY_INTERRUPTED = 'This reply was interrupted.';

/** Execution states in which a reply without a running turn is not finished. */
const CUT_OFF = new Set(['interrupted', 'paused', 'reconciliation_required']);

export function isCutOff(status: unknown): boolean {
  return typeof status === 'string' && CUT_OFF.has(status);
}

/** The id of the reply to a user message (`<user_msg_id>_reply`). */
export function replyIdOf(msgId: unknown): string | undefined {
  return typeof msgId === 'string' && msgId ? `${msgId}_reply` : undefined;
}

/** One reply from its stored row and what the screen shows of it. */
export function joinReply(stored: Turn, shown: Turn | null): Turn {
  if (!shown || (!shown.text && !shown.blocks?.length)) return stored;
  if (shown.text.startsWith(stored.text)) return shown;
  if (!stored.text.startsWith(shown.text)) return stored;
  const missed = stored.text.slice(shown.text.length);
  const blocks: TurnBlock[] = (shown.blocks ?? []).slice();
  const last = blocks[blocks.length - 1];
  if (last?.kind === 'text') blocks[blocks.length - 1] = { kind: 'text', text: last.text + missed };
  else blocks.push({ kind: 'text', text: missed });
  return { ...shown, text: stored.text, blocks };
}

/** The reply as the turn that further frames are appended to. */
export function openTurn(turn: Turn, executionId: string | undefined): Turn {
  return {
    ...turn,
    ...(executionId ? { executionId } : {}),
    blocks: turn.blocks ?? (turn.text ? [{ kind: 'text', text: turn.text }] : []),
    streaming: true,
  };
}

/** The turn with nothing left running: a call without a result did not finish. */
export function closeTurn(turn: Turn): Turn {
  return {
    ...turn,
    streaming: false,
    blocks: turn.blocks?.map((block): TurnBlock => (
      block.kind === 'tool' && block.call.status === 'running'
        ? { kind: 'tool', call: { ...block.call, status: 'error' } }
        : block
    )),
  };
}
