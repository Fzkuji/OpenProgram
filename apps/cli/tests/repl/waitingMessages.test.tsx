/** The Worker keeps what is sent while a turn runs; the terminal shows its list and takes messages back. */
import React from 'react';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { KEYS, renderWithKeys } from '../keyHarness.js';
import { FakeWorker, type Frame } from './fakeWorker.js';
import { screen } from './interactiveClient.js';
import { REPL } from '../../src/screens/REPL.js';
import { BackendClient } from '../../src/ws/client.js';

let worker: FakeWorker;
let client: BackendClient;
let stateDir: string;
let view: ReturnType<typeof renderWithKeys>;
let list: Frame[];
let revision: number;
let running: Frame | null;
/** Answers to `chat`, by its text, in place of the ordinary one. */
let refusals: Record<string, Frame>;

const until = (check: () => void | Promise<void>) => vi.waitFor(check, { timeout: 5000, interval: 10 });
const say = async (words: string) => { await view.type(words); await view.type(KEYS.enter); };
const lists = (extra: Frame = {}): Frame => ({ type: 'waiting_messages', data: { session_id: 's', revision: ++revision, messages: list, ...extra } });
const waitingMessage = (id: string, text: string, extra: Frame = {}): Frame => (
  { id, branch_id: 'main', text, files: [], queued_at: 1, state: 'waiting', waits_for: 'turn', ...extra });

const answer = (frame: Frame, send: (reply: Frame) => void) => {
  if (frame.action === 'load_session') {
    send({ type: 'session_loaded', data: {
      id: 's', request_id: frame.request_id, active_branch_id: 'main', run_active: !!running, run_task: running,
      messages: [{ id: 'u1', role: 'user', content: 'first question' }], waiting_messages: { revision: ++revision, messages: list },
    } });
  }
  if (frame.action === 'chat') {
    const refusal = refusals[frame.text];
    if (refusal) {
      delete refusals[frame.text];
      send({ type: 'chat_response', data: { type: 'error', session_id: 's', client_request_id: frame.client_request_id, msg_id: 'r', content: 'why', ...refusal } });
    } else if (running) {
      const message = waitingMessage(frame.client_request_id, frame.text, frame.now ? { state: 'into_turn', waits_for: undefined } : {});
      if (!list.some(({ id }) => id === message.id)) list = [...list, message];
      send(lists());
      send({ type: 'chat_waiting', data: { session_id: 's', client_request_id: frame.client_request_id, message } });
    }
  }
};

const start = async (task: Frame | null) => {
  running = task;
  view = renderWithKeys(<REPL client={client} initialConversation="s" altScreen={false} />);
  await until(() => expect(worker.sent('load_session')).toHaveLength(1));
  await until(() => expect(screen(view)).toContain('first question'));
};

beforeEach(async () => {
  stateDir = mkdtempSync(join(tmpdir(), 'op-waiting-'));
  [list, revision, refusals] = [[], 1, {}];
  worker = new FakeWorker();
  worker.greeting = [{ type: 'worker_capabilities', data: {}, server: { capabilities: ['repeat_send'] } }];
  worker.onFrame = answer;
  await worker.start();
  vi.stubEnv('OPENPROGRAM_STATE_DIR', stateDir);
  vi.stubEnv('OPENPROGRAM_BACKEND_URL', worker.httpUrl);
  client = new BackendClient(worker.wsUrl);
  client.connect();
  await until(() => expect(client.getState()).toBe('connected'));
});
afterEach(async () => {
  view.unmount();
  client.close();
  await worker.stop();
  vi.unstubAllEnvs();
  rmSync(stateDir, { recursive: true, force: true });
});

const TURN = { msg_id: 'u1', execution_id: 'e1', status_version: 1 };

it('sends once with wait, shows the list of the Worker, and Up fills the input only after the answer', async () => {
  await start(TURN);
  await say('second question');
  await until(() => expect(screen(view)).toContain('↳ second question'));
  expect(worker.sent('chat')).toMatchObject([{ text: 'second question', wait: true, expected_branch_id: 'main', client_request_id: expect.any(String) }]);

  // Another device: its message comes in, on this branch; one for another branch is not shown.
  list = [waitingMessage('phone', 'from the phone'), waitingMessage('side', 'elsewhere', { branch_id: 'side' }), ...list];
  worker.send(lists());
  await until(() => expect(screen(view)).toMatch(/↳ from the phone.*↳ second question/));
  expect(screen(view)).not.toContain('elsewhere');
  worker.send({ type: 'waiting_messages', data: { session_id: 's', revision: 1, messages: [] } });

  await view.type(`${KEYS.up}e`);
  await until(() => expect(worker.sent('waiting_message')).toHaveLength(1));
  const [asked] = worker.sent('waiting_message');
  expect(asked).toMatchObject({ session_id: 's', id: worker.sent('chat')[0]!.client_request_id, do: 'withdraw' });
  await view.settle();
  expect(screen(view)).toContain('↳ second question');
  list = list.filter(({ id }) => id !== asked!.id);
  worker.send(lists({ request_id: asked!.request_id }));
  await until(() => expect(screen(view)).toContain('> second question'));
  expect(screen(view)).not.toContain('↳ second question');

  // Edited, it is another message.
  await say(' again');
  await until(() => expect(worker.sent('chat')).toHaveLength(2));
  expect(worker.sent('chat')[1]).toMatchObject({ text: 'second question again' });
  expect(worker.sent('chat')[1]!.client_request_id).not.toBe(asked!.id);
}, 20000);

it('leaves the input as it was when the message has started meanwhile, and follows its turn', async () => {
  list = [waitingMessage('phone', 'from the phone')];
  await start(TURN);
  await until(() => expect(screen(view)).toContain('↳ from the phone'));
  await view.type(`${KEYS.up}e`);
  await until(() => expect(worker.sent('waiting_message')).toHaveLength(1));
  // The next turn is announced before the end of the one before it.
  worker.send({ type: 'running_task', data: { session_id: 's', msg_id: 'u2', execution_id: 'e2', run_seq: 5 } });
  worker.send({ type: 'running_task_clear', data: { session_id: 's', msg_id: 'u1', execution_id: 'e1', run_seq: 6 } });
  list = [];
  worker.send(lists({ request_id: worker.sent('waiting_message')[0]!.request_id, code: 'waiting_message_gone', error: 'gone' }));
  await until(() => expect(screen(view)).not.toContain('from the phone'));
  await view.type(KEYS.escape);
  await until(() => expect(worker.sent('execution.cancel')).toMatchObject([{ execution_id: 'e2' }]));
}, 20000);

it('puts a withdrawn message into the input when the answer was lost with its connection', async () => {
  list = [waitingMessage('phone', 'from the phone')];
  await start(TURN);
  await until(() => expect(screen(view)).toContain('↳ from the phone'));
  await view.type(`${KEYS.up}e`);
  await until(() => expect(worker.sent('waiting_message')).toHaveLength(1));
  list = [];
  worker.drop();
  await until(() => expect(screen(view)).toContain('> from the phone'));
}, 20000);

it('does not repeat for a Worker that would not recognise the message', async () => {
  await start(TURN);
  worker.onFrame = (frame, send) => { if (frame.action !== 'chat') answer(frame, send); };
  await say('second question');
  await until(() => expect(worker.sent('chat')).toHaveLength(1));
  worker.greeting = [];
  worker.drop();
  await until(() => expect(screen(view)).toContain('Delivery unconfirmed · second question'));
  expect(worker.sent('chat')).toHaveLength(1);
}, 20000);

it('says why a message is held, and which one joins the turn', async () => {
  list = [waitingMessage('a', 'held one', { state: 'held', code: 'branch_gone', note: 'The branch is gone.', waits_for: undefined })];
  await start(TURN);
  await until(() => expect(screen(view)).toMatch(/Not sent · held one.*The branch is gone\./));
  await say('/steer look at the tests');
  await until(() => expect(worker.sent('chat')).toMatchObject([{ text: 'look at the tests', wait: true, now: true }]));
  await until(() => expect(screen(view)).toContain('This turn · look at the tests'));
}, 20000);

it('repeats under the same id what was not answered, and keeps the order', async () => {
  await start(TURN);
  const image = join(stateDir, 'plan.png');
  writeFileSync(image, Buffer.from([1, 2, 3]));
  worker.onFrame = (frame, send) => { if (frame.action !== 'chat') answer(frame, send); };
  await view.type('look ');
  await view.type(KEYS.paste(image));
  await view.type(KEYS.enter);
  await say('then this');
  await until(() => expect(worker.sent('chat')).toHaveLength(1));
  await view.settle();
  expect(worker.sent('chat')).toHaveLength(1);
  worker.onFrame = answer;
  worker.drop();
  await until(() => expect(worker.sent('chat')).toHaveLength(3));
  const [first, repeat, next] = worker.sent('chat');
  expect(repeat).toEqual({ ...first, request_id: expect.any(String) });
  expect(repeat!.request_id).not.toBe(first!.request_id);
  expect(next!.text).toBe('then this');
  await until(() => expect(screen(view)).toMatch(/↳ look \[plan\.png\].*↳ then this/));
}, 20000);

it('keeps a message that the Worker refuses to keep', async () => {
  await start(TURN);
  refusals = { full: { code: 'waiting_full' }, old: { code: 'run_active' }, gone: { code: 'request_withdrawn' } };
  await say('gone');
  await until(() => expect(worker.sent('chat')).toHaveLength(1));
  await view.settle();
  expect(screen(view)).not.toContain('↳');
  await say('full');
  await until(() => expect(screen(view)).toContain('> full'));
  await view.type('\x17');
  // A Worker that keeps no messages: it goes again when the turn has ended.
  await say('old');
  await until(() => expect(worker.sent('chat')).toHaveLength(3));
  await view.settle();
  expect(screen(view)).toContain('↳ old');
  expect(worker.sent('chat')).toHaveLength(3);
  running = null;
  worker.send({ type: 'running_task_clear', data: { session_id: 's', msg_id: 'u1', execution_id: 'e1', run_seq: 6 } });
  await until(() => expect(worker.sent('chat')).toHaveLength(4));
  expect(worker.sent('chat')[3]!.client_request_id).toBe(worker.sent('chat')[2]!.client_request_id);
}, 20000);

it('hands over a message whose branch turned out to be busy', async () => {
  await start(null);
  running = TURN;
  await say('second question');
  await until(() => expect(screen(view)).toContain('↳ second question'));
  // It is read what runs, and Stop names that.
  await until(() => expect(worker.sent('load_session')).toHaveLength(2));
  await view.settle();
  expect(screen(view).split('second question')).toHaveLength(2);
  await view.type(KEYS.escape);
  await until(() => expect(worker.sent('execution.cancel')).toMatchObject([{ execution_id: 'e1' }]));
}, 20000);

it('shows what a command says that waited, without ending the turn', async () => {
  await start(TURN);
  worker.send({ type: 'chat_response', data: { type: 'local_command', session_id: 's', client_request_id: 'phone', command: 'task', content: 'Task output' } });
  await until(() => expect(screen(view)).toContain('Task output'));
  await view.type(KEYS.escape);
  await until(() => expect(worker.sent('execution.cancel')).toMatchObject([{ execution_id: 'e1' }]));
}, 20000);
