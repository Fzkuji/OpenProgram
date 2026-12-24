/** Private chats: marked, written to no file of this terminal, and deleted when they are left. */
import { readdirSync, readFileSync, statSync } from 'node:fs';
import { join } from 'node:path';
import { afterEach, describe, expect, it } from 'vitest';
import { KEYS } from '../keyHarness.js';
import { setNewChatPrivate } from '../../src/utils/draftStore.js';
import { interactive, output, screen, temporaryState } from './interactiveClient.js';

temporaryState();
afterEach(() => setNewChatPrivate(false));

/** Everything written below the state directory. */
const written = (folder = process.env.OPENPROGRAM_STATE_DIR!): string => readdirSync(folder)
  .map((name) => join(folder, name)).map((path) => (statSync(path).isDirectory() ? written(path) : readFileSync(path, 'utf8'))).join('\n');

const deleted = (frame: Record<string, unknown>, status: string) => ({
  type: 'session_delete_result', data: { action: 'delete_session', request_id: frame.request_id, session_id: frame.session_id, status },
});

describe('/private', () => {
  it('starts one, keeps what is typed out of every file, and deletes it on /new', async () => {
    const { view, messages, chats, sendText, emit } = interactive(null);
    try {
      await sendText('/private');
      expect(output(view)).toContain('Private chat. It is not in the list');
      expect(screen(view)).toMatch(/\bprivate\b/);
      await sendText('my secret question');
      const [chat] = chats();
      expect(chat).toMatchObject({ private: true, text: 'my secret question' });
      const id = chat!.session_id;
      emit({ type: 'chat_ack', data: { session_id: id, client_request_id: chat!.client_request_id, execution_id: 'run', msg_id: 'u', status_version: 1 } });
      await view.type('half a secret');
      await new Promise((resolve) => setTimeout(resolve, 400));
      expect(written()).not.toContain('secret');
      for (const _ of 'half a secret') await view.type('\x7f');
      emit({ type: 'chat_response', data: { session_id: id, type: 'result', execution_id: 'run', msg_id: 'u', content: 'done' } });
      await view.settle();
      await sendText('/rename public name');
      await sendText('/export');
      expect(messages('rename_session')).toHaveLength(0);
      expect(output(view)).toContain('A private chat is not exported.');

      await sendText('/new');
      expect(messages('delete_session')).toHaveLength(1);
      expect(messages('delete_session')[0]).toMatchObject({ session_id: id });
      emit(deleted(messages('delete_session')[0]!, 'deleted'));
      await view.settle();
      expect(output(view)).toContain('The private chat was deleted.');
      // The next one is an ordinary conversation again, also for the input history.
      await sendText('ordinary words');
      expect(chats().at(-1)).not.toHaveProperty('private');
      expect(written()).toContain('ordinary words');
      expect(written()).not.toContain('secret');
    } finally { view.unmount(); }
  });

  it('is deleted before the terminal leaves, and /delete does it once', async () => {
    const leaving = interactive(null);
    try {
      await leaving.sendText('/private');
      await leaving.sendText('hello');
      const { session_id: id, client_request_id } = leaving.chats()[0]!;
      leaving.emit({ type: 'chat_ack', data: { session_id: id, client_request_id, execution_id: 'run', msg_id: 'u', status_version: 1 } });
      await leaving.sendText('/quit');
      expect(leaving.messages('delete_session')).toHaveLength(1);
      expect(leaving.view.exited()).toBe(false);
      leaving.emit(deleted(leaving.messages('delete_session')[0]!, 'deleted'));
      await leaving.view.settle();
      expect(leaving.view.exited()).toBe(true);
    } finally { leaving.view.unmount(); }
  });

  it('marks one that was started elsewhere and leaves it alone', async () => {
    const { view, messages, sendText, emit } = interactive('selected', { loaded: false });
    try {
      emit({ type: 'session_loaded', data: {
        id: 'selected', active_branch_id: null, messages: [], run_active: false, run_seq: 0, summary: { private: true },
      } });
      await view.settle();
      expect(output(view)).toContain('It was started elsewhere');
      await sendText('/new');
      expect(messages('delete_session')).toHaveLength(0);
    } finally { view.unmount(); }
  });
});
