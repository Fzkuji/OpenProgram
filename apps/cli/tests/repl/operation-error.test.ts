import { describe, expect, it } from 'vitest';

import { handleOperationErrorEnvelope } from '../../src/screens/repl/useWsEvents.js';
import type { WsEnvelope } from '../../src/ws/client.js';


describe('operation_error dispatch', () => {
  it('shows one low-sensitivity failure without clearing unrelated turn state', () => {
    const turns: Array<{ text: string }> = [];
    const ctx = {
      conversationId: 'session-1',
      pushSystem: (text: string) => { turns.push({ text }); },
    };
    const handled = handleOperationErrorEnvelope({
      type: 'operation_error',
      data: {
        action: 'set_setting',
        code: 'handler_error',
        message: 'secret=/private/credential',
      },
    }, ctx);

    expect(handled).toBe(true);
    expect(turns).toHaveLength(1);
    expect(turns[0]?.text).toBe('error: action set_setting failed');
    expect(JSON.stringify(turns)).not.toContain('credential');
  });

  it('says so when the conversation does not exist', () => {
    const turns: Array<{ text: string }> = [];
    handleOperationErrorEnvelope({
      type: 'operation_error',
      data: { action: 'load_session', code: 'session_not_found', session_id: 'gone' },
    }, {
      conversationId: 'gone',
      pushSystem: (text: string) => { turns.push({ text }); },
    });
    expect(turns.map((turn) => turn.text)).toEqual(['This conversation no longer exists.']);
  });

  it('rejects unsafe action metadata and ignores unrelated frames', () => {
    const turns: Array<{ text: string }> = [];
    const ctx = {
      conversationId: 'session-b',
      pushSystem: (text: string) => { turns.push({ text }); },
    };
    expect(handleOperationErrorEnvelope({ type: 'pong' } as WsEnvelope, ctx as never)).toBe(false);
    expect(handleOperationErrorEnvelope({
      type: 'operation_error',
      data: { action: 'line\nbreak', code: 'unknown_action' },
    }, ctx as never)).toBe(true);

    expect(turns[0]?.text).toBe('error: unknown action ?');

    expect(handleOperationErrorEnvelope({
      type: 'operation_error',
      data: {
        action: 'set_setting',
        session_id: 'session-a',
        code: 'handler_error',
      },
    }, ctx as never)).toBe(true);
    expect(turns).toHaveLength(1);
  });

  it('consumes legacy action errors without private details', () => {
    const turns: Array<{ text: string }> = [];
    const ctx = {
      conversationId: 'session-1',
      pushSystem: (text: string) => { turns.push({ text }); },
    };

    expect(handleOperationErrorEnvelope({
      type: 'action_error',
      data: { action: 'missing_handler', message: 'private detail' },
    }, ctx)).toBe(true);
    expect(turns[0]?.text).toBe('error: unknown action missing_handler');
    expect(JSON.stringify(turns)).not.toContain('private detail');
  });
});
