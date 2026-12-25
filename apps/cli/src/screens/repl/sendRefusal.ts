/**
 * What an error frame says about a message the Worker has not acknowledged.
 *
 * The rule of `openprogram/interfaces/send_refusal.py`, check by check. An
 * answer belongs to one transmission: it names the action, the conversation
 * and the `request_id` of that transmission. A frame that lacks or
 * contradicts one of them says nothing about this message. An earlier
 * transmission of a repeated message may have been taken, so refusing the
 * repeat does not say that nothing ran.
 */
import type { WsEnvelope } from '../../ws/client.js';
import { SEND_REFUSALS } from '../../ws/wire.generated.js';
import type { PendingSend } from './cancelExecution.js';
import { tr } from '../../i18n.js';

/** `refused` holds what to show: nothing ran. Null: the turn may be running. */
export interface SendAnswer { refused: string | null }

export function sendAnswer(
  frame: WsEnvelope, send: PendingSend | null, transmission: string | undefined, repeated = false,
): SendAnswer | null {
  let source: { action?: unknown; code?: unknown; session_id?: unknown; request_id?: unknown; client_request_id?: unknown } | undefined;
  let code: unknown;
  if (frame.type === 'error') {
    // The Worker's own `detail` names scopes and conversations: it is never shown.
    if (frame.error !== 'forbidden' || 'data' in frame) return null;
    source = frame;
    code = 'forbidden';
  } else if (frame.type === 'action_error' || frame.type === 'operation_error') {
    source = frame.data;
    code = source?.code;
  } else return null;
  if (!source || !send || !transmission || source.action !== 'chat' || source.session_id !== send.sessionId
    || source.request_id !== transmission || ('client_request_id' in source && source.client_request_id !== send.requestId)) return null;
  const refusal = !repeated && typeof code === 'string' && Object.hasOwn(SEND_REFUSALS, code)
    ? SEND_REFUSALS[code as keyof typeof SEND_REFUSALS] : undefined;
  return { refused: refusal ? tr(refusal.message, refusal.message_zh) : null };
}
