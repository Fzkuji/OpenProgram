import { describe, expect, it, vi } from 'vitest';
import { handleChannelTurn, type ChannelTurnPayload } from '../../src/screens/repl/wsHandlers/handleChannelTurn.js';
import type { WsEventsCtx } from '../../src/screens/repl/useWsEvents.js';

describe('handleChannelTurn text boundary', () => {
  it.each([null, 1, { text: 'unexpected' }, ['unexpected']])(
    'preserves foreign text and drops malformed focused text: %j',
    (text) => {
      let background = {
        foreign: { convId: 'foreign', userText: 'previous user', finalText: 'previous reply' },
      };
      const fromChannel = vi.fn();
      const ctx = {
        conversationId: 'focused',
        setChannelActivityByConv: (update: (rows: typeof background) => typeof background) => {
          background = update(background);
        },
        transcript: { fromChannel },
      } as unknown as WsEventsCtx;
      const payload = {
        session_id: 'foreign', user: { text }, assistant: { text },
      } as unknown as ChannelTurnPayload;
      handleChannelTurn(payload, ctx, vi.fn());
      expect(background.foreign).toMatchObject({
        userText: 'previous user', finalText: 'previous reply', streaming: false,
      });
      handleChannelTurn({ ...payload, session_id: 'focused' }, ctx, vi.fn());
      expect(fromChannel).not.toHaveBeenCalled();
    },
  );

  it('retains valid focused messages and explicit empty foreign text', () => {
    let background: Record<string, unknown> = {};
    const fromChannel = vi.fn();
    const ctx = {
      conversationId: 'focused',
      setChannelActivityByConv: (update: (rows: typeof background) => typeof background) => {
        background = update(background);
      },
      transcript: { fromChannel },
    } as unknown as WsEventsCtx;
    handleChannelTurn({
      session_id: 'focused', user: { id: 'u', text: 'hello', source: 'wechat', peer_display: 'Ann' }, assistant: { id: 'a', text: 'reply' },
    }, ctx, vi.fn());
    expect(fromChannel).toHaveBeenCalledExactlyOnceWith('u', '[wechat:Ann] hello', 'a');
    handleChannelTurn({ session_id: 'foreign', user: { text: '' }, assistant: { text: '' } }, ctx, vi.fn());
    expect(background.foreign).toMatchObject({ userText: '', finalText: '' });
  });
});
