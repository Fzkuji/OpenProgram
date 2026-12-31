/** /compare: one message to several models, their replies side by side, and one of them taken over. */
import { describe, expect, it } from 'vitest';
import { KEYS } from '../keyHarness.js';
import { interactive, output, screen, temporaryState } from './interactiveClient.js';

temporaryState();

const model = (name: string, fields: object = {}) => ({
  model: `lab/${name}`, name: name.toUpperCase(), provider: 'lab', provider_label: 'Lab', vision: true,
  thinking_levels: [], default_effort: null, price_in: 1, price_out: 10, included: false, ready: true, ...fields,
});
const OPTIONS = {
  ok: true, models: [model('one'), model('two', { thinking_levels: ['low', 'high'], default_effort: 'low' }), model('three', { price_in: null, price_out: null })],
  columns: [{ model: 'lab/one' }, { model: 'lab/two', effort: 'low' }], tools: 'none', context_tokens: 100_000, reply_tokens: 1000,
};
const column = (name: string, fields: object = {}) => ({
  model: `lab/${name}`, name: name.toUpperCase(), msg_id: `m-${name}`, reply_id: `m-${name}_reply`, status: 'done',
  started_at: 100, finished_at: 112, tokens: { input: 1200, output: 80 }, cost_usd: 0.002, included: false, reads_pictures: true, ...fields,
});

function compareClient(session: string | null = 'selected') {
  const it = interactive(session);
  const answer = async (action: string, type: string, data: object) => {
    await it.view.settle();
    const frame = it.messages(action).at(-1)!;
    it.emit({ type, data: { request_id: frame.request_id, session_id: frame.session_id, ...data } });
    await it.view.settle();
  };
  return { ...it, answer };
}

describe('/compare', () => {
  it('chooses the models, sends one message to all, and goes on from a reply', async () => {
    const { view, messages, chats, sendText, emit, answer, ack } = compareClient();
    try {
      await sendText('/compare');
      await answer('compare_state', 'compare_state', { ok: false, code: 'compare_gone', error: 'none' });
      await answer('compare_options', 'compare_options', OPTIONS);
      expect(screen(view)).toMatch(/Use for the next message.*About \$0\.220.*ONE.*\$1\.00 in, \$10\.00 out per 1M tokens.*TWO · low.*Tools: off/);
      // Enter on the first row.
      await view.type(KEYS.enter);
      await view.settle();
      expect(screen(view)).toContain('The next message goes to one, two (low) · /compare off');

      await sendText('Which is faster?');
      expect(chats()[0]).toMatchObject({ text: 'Which is faster?', compare: { columns: OPTIONS.columns, tools: 'none' } });
      expect(screen(view)).not.toContain('The next message goes to');
      ack(chats()[0]!.client_request_id, 'run-1');
      await view.settle();
      expect(messages('compare_state').at(-1)).toMatchObject({ session_id: 'selected', message_id: 'user-run-1', texts: true });
      const comparison = { id: 'user-run-1', tools: 'none', pictures: false, taken: null, columns: [
        column('one', { text: 'The **first**.' }), column('two', { effort: 'low', status: 'running', finished_at: null, tokens: undefined, text: 'Half a' }),
      ] };
      await answer('compare_state', 'compare_state', { ok: true, comparison });
      expect(screen(view)).toMatch(/Compare models.*ONE.*12s · 1\.2k in, 80 out · \$0\.0020.*TWO · low.*answering.*The first\./);

      // Ctrl+C stops the turn and with it the other models.
      await view.type('\x03');
      expect(messages('compare_stop')).toMatchObject([{ session_id: 'selected', message_id: 'user-run-1' }]);
      expect(messages('compare_stop')[0]).not.toHaveProperty('column');

      await view.type('\x1b[C');
      expect(screen(view)).toContain('Half a');
      await view.type('s');
      expect(messages('compare_stop').at(-1)).toMatchObject({ message_id: 'user-run-1', column: 1 });
      await answer('compare_stop', 'compare_stopped', { ok: true });
      const failed = { ...comparison, columns: [comparison.columns[0], column('two', { status: 'failed', error: 'Quota used up.', text: '' })] };
      await answer('compare_state', 'compare_state', { ok: true, comparison: failed });
      expect(screen(view)).toMatch(/TWO.*Failed.*Quota used up\./);
      await view.type('r');
      expect(messages('compare_retry').at(-1)).toMatchObject({ column: 1 });
      await answer('compare_retry', 'compare_retried', { ok: false, error: 'Wait for the other one.' });
      expect(output(view)).toContain('Not asked again: Wait for the other one.');

      // Another window stopped or finished one.
      const reads = messages('compare_state').length;
      emit({ type: 'comparison_changed', data: { session_id: 'selected', id: 'user-run-1' } });
      expect(messages('compare_state').length).toBe(reads + 1);

      await view.type('\x1b[D');
      await view.type(KEYS.enter);
      expect(messages('compare_take').at(-1)).toMatchObject({ message_id: 'user-run-1', column: 0 });
      await answer('compare_take', 'compare_taken', { ok: true });
      expect(screen(view)).not.toContain('Compare models');
      expect(messages('load_session').length).toBeGreaterThan(0);
    } finally { view.unmount(); }
  });

  it('changes a model and its effort, reads the tools it may use, and is given up', async () => {
    const { view, chats, sendText, answer } = compareClient(null);
    try {
      await sendText('/compare');
      await answer('compare_options', 'compare_options', { ...OPTIONS, columns: [{ model: 'lab/one' }] });
      expect(screen(view)).toContain('choose at least two models');
      await view.type(KEYS.enter);
      expect(output(view)).toContain('Not yet: choose at least two models.');
      // Use · ONE · Add a model.
      await view.type(KEYS.down); await view.type(KEYS.down); await view.type(KEYS.enter);
      expect(screen(view)).toMatch(/Which model.*THREE.*price unknown/);
      await view.type('two'); await view.type(KEYS.enter);
      expect(screen(view)).toContain('Thinking effort of TWO');
      await view.type('high'); await view.type(KEYS.enter);
      expect(screen(view)).toContain('TWO · high');
      await view.type('Tools'); await view.type(KEYS.enter);
      expect(screen(view)).toContain('Tools: read only');
      // The filter is still typed: only the tools are listed.
      for (let i = 0; i < 5; i += 1) await view.type('\x7f');
      await view.type('Use for'); await view.type(KEYS.enter);
      expect(screen(view)).toContain('one, two (high) with read-only tools');
      await sendText('/compare off');
      expect(screen(view)).toContain('The next message goes to one model.');
      await sendText('plain');
      expect(chats()[0]).not.toHaveProperty('compare');
    } finally { view.unmount(); }
  });

  it('keeps the models of a message that waits, also when it is edited', async () => {
    const { view, chats, sendText, answer, ack, emit, messages } = compareClient();
    try {
      await sendText('first');
      ack(chats()[0]!.client_request_id, 'run-1');
      await sendText('/compare new');
      await answer('compare_options', 'compare_options', OPTIONS);
      await view.type(KEYS.enter);
      await sendText('to both');
      const { client_request_id: id, session_id, compare } = chats()[1] as Record<string, string>;
      expect(compare).toMatchObject({ columns: [{ model: 'lab/one' }, { model: 'lab/two' }] });
      const list = (revision: number, waiting: object[], request_id?: unknown) => emit({ type: 'waiting_messages', data: { session_id, revision, messages: waiting, request_id } });
      const message = { id, branch_id: '', text: 'to both', files: [], compare, queued_at: 1, state: 'waiting', waits_for: 'turn' };
      list(1, [message]);
      emit({ type: 'chat_waiting', data: { session_id, client_request_id: id, message } });
      await view.settle();
      expect(screen(view)).toContain('To 2 models · to both');
      expect(screen(view)).not.toContain('The next message goes to');
      // ↑ selects the waiting message, Enter takes it back into the input.
      await view.type('\x1b[A'); await view.type(KEYS.enter);
      list(2, [], messages('waiting_message')[0]!.request_id);
      await view.settle();
      expect(screen(view)).toContain('The next message goes to one, two (low)');
      expect(screen(view)).not.toContain('To 2 models');
    } finally { view.unmount(); }
  });

  it('follows a reply asked for again, and says what keeps a comparison from being chosen', async () => {
    const { view, messages, sendText, answer } = compareClient();
    try {
      await sendText('/compare replies');
      const comparison = { id: 'm-one', tools: 'none', pictures: false, taken: null, columns: [
        column('one', { status: 'failed', error: 'Overloaded.' }), column('two', { status: 'gone', reply_id: undefined, tokens: undefined }),
      ] };
      await answer('compare_state', 'compare_state', { ok: true, comparison });
      await view.type('\x1b[C');
      expect(screen(view)).toMatch(/Not in this conversation.*This reply was deleted/);
      await view.type('\x1b[D');
      const loads = messages('load_session').length;
      await view.type('r');
      await answer('compare_retry', 'compare_retried', { ok: true, active_branch_id: 'b9', head_id: 'n', effort: 'low' });
      expect(messages('load_session').length).toBeGreaterThan(loads);
      await view.type(KEYS.escape);

      await sendText('/compare new');
      await answer('compare_options', 'compare_options', { ...OPTIONS, models: [model('one')], columns: [{ model: 'lab/one' }] });
      expect(screen(view)).toContain('only one model is enabled');
      expect(screen(view)).not.toContain('Add a model');
    } finally { view.unmount(); }
  });

  it('says why the models were not read and asks again', async () => {
    const { view, messages, sendText, answer } = compareClient();
    try {
      await sendText('/compare new');
      await answer('compare_options', 'compare_options', { ok: false, code: 'failed', error: 'disk is full' });
      expect(screen(view)).toContain('Not read: disk is full');
      await view.type(KEYS.enter);
      expect(messages('compare_options')).toHaveLength(2);
      await answer('compare_options', 'compare_options', { ...OPTIONS, models: [], columns: [] });
      expect(screen(view)).toContain('No model is enabled.');
    } finally { view.unmount(); }
  });
});
