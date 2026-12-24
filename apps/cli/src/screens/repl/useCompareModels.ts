/**
 * Comparing models: which models the next message goes to, and the replies
 * once it is sent (openprogram/interfaces/server/websocket_actions/compare.py).
 * The choice belongs to one conversation and to one message.
 */
import { useEffect, useRef, useState } from 'react';
import type { CompareRequest } from '../../../../web/lib/chat/compare/comparison-facts.ts';
import type { BackendClient } from '../../ws/client.js';
import { tr } from '../../i18n.js';

export { filesNote } from '../../../../web/lib/chat/compare/comparison-facts.ts';
export type { CompareRequest };

/** `onStarted` is told of the message once the Worker has taken it. */
export function useCompareModels(client: BackendClient, sessionId: string | undefined, onStarted: (sessionId: string, messageId: string) => void) {
  const [choice, setChoice] = useState<{ sessionId?: string; request: CompareRequest } | null>(null);
  const sent = useRef<string | null>(null);
  /** The comparison that is the last message of its conversation. */
  const last = useRef<{ sessionId: string; messageId: string } | null>(null);
  const told = useRef(onStarted);
  told.current = onStarted;
  useEffect(() => client.on((frame) => {
    if (frame.type !== 'chat_ack') return;
    const { client_request_id: id, session_id: session, msg_id: message } = frame.data as { client_request_id?: string; session_id?: string; msg_id?: string };
    if (id && id === sent.current && session && message) {
      sent.current = null;
      last.current = { sessionId: session, messageId: message };
      told.current(session, message);
    } else if (session && session === last.current?.sessionId) last.current = null;
  }), [client]);
  const chosen = choice && choice.sessionId === sessionId ? choice.request : null;
  return {
    chosen,
    choose: (request: CompareRequest | null) => setChoice(request && { sessionId, request }),
    /** The message with this `client_request_id` went to the chosen models. */
    sentAs: (requestId: string) => { sent.current = requestId; setChoice(null); },
    /** Stopping the turn stops the other models of its message too. */
    stopOthers: () => {
      if (!last.current || last.current.sessionId !== sessionId) return;
      client.send({ action: 'compare_stop', session_id: last.current.sessionId, message_id: last.current.messageId });
    },
  };
}

/** One line for the models a message goes to. */
export function choiceLine({ columns, tools }: CompareRequest): string {
  const names = columns.map(({ model, effort }) => model.slice(model.indexOf('/') + 1) + (effort ? ` (${effort})` : ''));
  return tr(`The next message goes to ${names.join(', ')}${tools === 'read_only' ? tr(' with read-only tools', '（使用只读工具）') : ''} · /compare off`, `下一条消息会发给 ${names.join(', ')}${tools === 'read_only' ? tr(' with read-only tools', '（使用只读工具）') : ''} · /compare off`);
}
