// What a reply that is being written is doing: one rule, over the states the server sends.
import assert from 'node:assert/strict';
import test from 'node:test';
import { doingOf, doingWords } from '../../../components/chat/messages/execution/doing.ts';
import { conversationState, stateWords } from '../../../lib/session-store/conversation-state.ts';

const en = (english) => english;
const zh = (_english, chinese) => chinese;
const call = (state, tool, input, reason) => ({ type: 'tool', tool, state, reason, tool_call_id: 'c', input: JSON.stringify(input) });
const said = (blocks, facts, text = en) => doingWords(doingOf(blocks, facts), text);

test('text that stands last is the reply being written, also after a call left running', () => {
  const words = [{ type: 'text', text: 'Now I' }];
  assert.equal(said(words), 'Writing the reply');
  assert.equal(said([call('running', 'read', { path: 'a.ts' }), ...words]), 'Writing the reply');
  assert.equal(said([...words, { type: 'thinking', text: 'hm' }], {}, zh), '正在思考');
  assert.equal(said([]), 'Thinking');
});

test('the newest running call is named in the present tense, a command by its program', () => {
  const edit = call('running', 'edit', { file_path: '/x/a.css' });
  assert.equal(said([call('running', 'bash', { command: 'npm test' }), edit]), 'Editing a.css');
  assert.equal(said([edit], {}, zh), '正在修改 a.css');
  assert.equal(said([call('running', 'bash', { command: 'cd /tmp && sleep 12; echo done' })]), 'Running sleep 12');
  assert.equal(said([call('running', 'bash', { command: 'npm test' }), call('done', 'read', { path: 'a.ts' })], {}, zh), '正在运行 npm test');
});

test('a call that waits is named only while none runs; a retry and a compaction come first', () => {
  const waits = call('waiting', 'bash', { command: 'make' }, 'approval');
  assert.equal(said([waits]), 'Waits for approval');
  assert.equal(said([call('running', 'read', { path: 'a.ts' }), waits]), 'Reading a.ts');
  assert.equal(said([waits], { retry: { attempt: 2, maxAttempts: 3 } }), 'Retrying (2/3)');
  assert.equal(said([], { retry: { attempt: 2 }, compacting: true }), 'Compacting the context');
});

test('a conversation that waits is not one that works, whatever runs in it', () => {
  assert.equal(stateWords(conversationState({ status: 'needs_input' }, true), zh), '需要你处理');
  assert.equal(stateWords(conversationState({ status: 'failed', unread: true }, true), en), 'Running');
});
