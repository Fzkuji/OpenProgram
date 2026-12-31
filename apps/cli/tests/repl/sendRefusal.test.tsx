/** The frames that answer a send without admitting it, on the production REPL.
 *  The cases are the ones every client is tested with. */
import { readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, expect, it, vi } from 'vitest';
import { KEYS } from '../keyHarness.js';
import { setLanguage } from '../../src/i18n.js';
import { SEND_REFUSALS } from '../../src/ws/wire.generated.js';
import { interactive, screen, temporaryState } from './interactiveClient.js';

temporaryState();

interface Case { name: string; expect: 'refused' | 'unknown' | 'ignored'; code?: keyof typeof SEND_REFUSALS; after_ack?: boolean; frames: object[] }
const { cases, cases_after_repeat: repeatCases } = JSON.parse(readFileSync(
  new URL('../../../../tests/fixtures/sending/refusal_frames.json', import.meta.url), 'utf8')) as Record<string, Case[]>;

/** The case's frames, answering `chat`. */
const framesOf = (frames: object[], chat: Record<string, unknown>, earlier: unknown = 'earlier-transmission'): object[] => {
  const values: Record<string, unknown> = {
    $session: chat.session_id, $logical: chat.client_request_id, $transport: chat.request_id,
    $earlier: earlier, $other_session: 'other-session', $other_logical: 'other-send',
  };
  return JSON.parse(JSON.stringify(frames), (_, value) => (typeof value === 'string' && value in values ? values[value] : value));
};

const idle = (run_seq: number) => ({ type: 'session_loaded', data: {
  id: 'selected', active_branch_id: null, messages: [], run_active: false, run_seq,
} });

describe('an answer that does not admit the message', () => {
  it.each(cases)('$expect: $name', async ({ expect: outcome, code, after_ack, frames }) => {
    const { view, sendText, chats, messages, ack, emit } = interactive();
    try {
      const image = join(process.env.OPENPROGRAM_STATE_DIR!, 'plan.png');
      writeFileSync(image, Buffer.from([1, 2, 3]));
      await view.type('original ');
      await view.type(KEYS.paste(image));
      await view.type(KEYS.enter);
      const [sent] = chats();
      if (after_ack) ack(sent!.client_request_id, 'mine');
      await view.type('typed since');
      for (const frame of framesOf(frames, sent!)) emit(frame);
      await view.settle();
      const shown = screen(view);
      expect(chats()).toHaveLength(1);
      expect(shown).not.toMatch(/missing scope|Reconnect before continuing|error:/);
      expect(shown.split('Delivery unconfirmed · original')).toHaveLength(outcome === 'unknown' ? 2 : 1);
      expect(shown.split('was not sent')).toHaveLength(outcome === 'refused' ? 2 : 1);
      if (outcome === 'refused') expect(shown).toContain(`${SEND_REFUSALS[code!].message} It is back in the input.`);
      if (outcome === 'unknown') {
        emit(idle(1));
        await view.settle();
      }

      await view.type(KEYS.enter);
      if (outcome === 'refused') {
        // Back in the input once, with its file, before what was typed.
        expect(chats()).toHaveLength(2);
        expect(chats()[1]!.text).toBe(`${String(sent!.text)}\ntyped since`);
        expect(chats()[1]!.attachments).toEqual(sent!.attachments);
        expect(chats()[1]!.client_request_id).not.toBe(sent!.client_request_id);
      } else if (outcome === 'unknown') {
        expect(chats().map(chat => chat.text)).toEqual([sent!.text, 'typed since']);
        await view.type(KEYS.escape);
      } else {
        // The next message goes to the Worker once that has answered this one, whose turn still runs.
        expect(chats()).toHaveLength(after_ack ? 2 : 1);
        if (!after_ack) ack(sent!.client_request_id, 'mine');
        await view.settle();
        expect(chats().map(chat => chat.text)).toEqual([sent!.text, 'typed since']);
        await view.type(KEYS.escape);
        await view.settle();
        expect(messages('execution.cancel')).toMatchObject([{ execution_id: 'mine' }]);
      }
    } finally { view.unmount(); }
  });
});

it('says why in Chinese to a reader of Chinese', async () => {
  setLanguage('zh');
  const { view, sendText, chats, emit } = interactive();
  try {
    await sendText('original');
    const refused = cases!.find(({ code }) => code === 'forbidden')!;
    for (const frame of framesOf(refused.frames, chats()[0]!)) emit(frame);
    await view.settle();
    expect(screen(view)).toContain(SEND_REFUSALS.forbidden.message_zh);
  } finally { view.unmount(); setLanguage('en'); }
});

describe.each(['request_pending', 'a lost connection', 'an edit left unchanged'] as const)('an answer to a repeat after %s', after => {
  it.each(repeatCases!)('$expect: $name', async ({ expect: outcome, frames }) => {
    const { view, sendText, chats, ack, emit, reply, connection } = interactive();
    try {
      await sendText('original');
      const first = chats()[0]!;
      const id = first.client_request_id;
      if (after === 'request_pending') {
        reply({ type: 'error', code: 'request_pending', client_request_id: id, retry_after_ms: 100, content: 'pending' });
      } else if (after === 'a lost connection') {
        connection('disconnected');
        connection('connected');
        emit({ type: 'worker_capabilities', data: {}, server: { capabilities: ['repeat_send'] } });
      } else {
        for (const frame of framesOf([{ type: 'operation_error', data: {
          action: 'chat', code: 'handler_error', session_id: '$session', request_id: '$transport' } }], first)) emit(frame);
        emit(idle(1));
        await view.settle();
        await view.type(KEYS.up + 'e' + KEYS.enter);
      }
      await vi.waitFor(() => expect(chats()).toHaveLength(2), { interval: 10 });
      const repeat = chats()[1]!;
      expect(repeat.client_request_id).toBe(id);
      for (const frame of framesOf(frames, repeat, first.request_id)) emit(frame);
      emit(idle(2));
      await view.settle();
      expect(screen(view)).not.toContain('was not sent');
      expect(chats()).toHaveLength(2);
      if (outcome === 'ignored') {
        expect(screen(view)).not.toContain('Delivery unconfirmed');
        ack(id, 'mine');
      } else {
        expect(screen(view)).toContain('Delivery unconfirmed · original');
        await view.type(KEYS.up + 'e' + KEYS.enter);
        // One of them may be running, so the message keeps its id.
        expect(chats().map(chat => chat.client_request_id)).toEqual([id, id, id]);
      }
    } finally { view.unmount(); }
  });
});
