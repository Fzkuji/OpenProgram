/**
 * channel_turn WS envelope handler.
 *
 * Channels worker emits this once per inbound turn (wechat /
 * telegram / ...) after persisting the user msg + assistant reply.
 * Two paths:
 *
 *   - Current conv: name the writer of the turn, whose rows arrive as
 *     a transcript update.
 *   - Foreign conv: surface in the ambient activity feed so the
 *     user sees that the channel processed a turn even when staring
 *     at a different session.
 */
import type { WsEventsCtx } from '../useWsEvents.js';

export interface ChannelTurnPayload {
  session_id: string;
  user?: { id?: string; text?: string; source?: string; peer_display?: string };
  assistant?: { id?: string; text?: string };
}

export function handleChannelTurn(
  d: ChannelTurnPayload,
  c: WsEventsCtx,
  markSessionLive: (convId?: string) => void,
): void {
  if (d.session_id !== c.conversationId) {
    if (d.session_id) {
      c.setChannelActivityByConv((m) => {
        const prev = m[d.session_id] ?? {
          convId: d.session_id,
          streamingText: '',
          streaming: false,
          lastUpdate: Date.now(),
        };
        return {
          ...m,
          [d.session_id]: {
            ...prev,
            source: d.user?.source ?? prev.source,
            peerDisplay: d.user?.peer_display ?? prev.peerDisplay,
            userText: typeof d.user?.text === 'string' ? d.user.text : prev.userText,
            finalText: typeof d.assistant?.text === 'string' ? d.assistant.text : prev.finalText,
            streaming: false,
            lastUpdate: Date.now(),
          },
        };
      });
      markSessionLive(d.session_id);
    }
    return;
  }

  // The two rows come as a transcript update; the frame names who wrote.
  const text = typeof d.user?.text === 'string' ? d.user.text : '';
  const reply = typeof d.assistant?.text === 'string' ? d.assistant.text : '';
  if (!text && !reply) return;
  const tag = d.user?.peer_display ? `[${d.user.source ?? 'channel'}:${d.user.peer_display}] ` : '';
  c.transcript.fromChannel(text ? d.user?.id : undefined, tag + text, reply ? d.assistant?.id : undefined);
  markSessionLive(d.session_id);
}
