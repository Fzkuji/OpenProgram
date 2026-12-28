import React from 'react';
import { mkdtempSync, rmSync } from 'fs';
import { tmpdir } from 'os';
import { join } from 'path';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { KEYS, renderWithKeys } from '../keyHarness.js';
import { FakeWorker, type Frame } from './fakeWorker.js';
import { BackendClient } from '../../src/ws/client.js';
import { ThemeProvider } from '../../src/theme/ThemeProvider.js';
import type { Turn } from '../../src/components/Turn.js';
import { REPL } from '../../src/screens/REPL.js';
import { getDraft, setDraft } from '../../src/utils/draftStore.js';

// The real REPL and socket client against a Worker that stops during a turn
// and starts again on the same port. The two components below record what
// they are given: the renderer writes only changed cells, so its output does
// not hold the whole screen.
const shown = vi.hoisted(() => ({
  committed: [] as Turn[], streaming: null as Turn | null, spinner: null as string | null,
  detail: undefined as string | undefined,
}));
vi.mock('../../src/components/Messages.js', () => ({
  Messages: (props: { committed: Turn[]; streaming: Turn | null }) => {
    shown.committed = props.committed;
    shown.streaming = props.streaming;
    return null;
  },
}));
vi.mock('../../src/components/Spinner.js', async () => {
  const { useEffect } = await import('react');
  return {
    Spinner: ({ verb, detail }: { verb: string; detail?: string }) => {
      useEffect(() => { shown.spinner = verb; shown.detail = detail; });
      useEffect(() => () => { shown.spinner = null; }, []);
      return null;
    },
  };
});

let worker: FakeWorker;
let client: BackendClient;
let stateDir = '';
let sessionId = '';
let view: ReturnType<typeof renderWithKeys>;
let turns = 0;
let active = { msg_id: '', execution_id: '' };

const render = () => renderWithKeys(
  <ThemeProvider>
    <REPL client={client} />
  </ThemeProvider>,
);

const SPINNER = 'spinner:';
const INTERRUPTED = 'This reply was interrupted.';

beforeEach(async () => {
  stateDir = mkdtempSync(join(tmpdir(), 'op-restart-'));
  worker = new FakeWorker();
  await worker.start();
  vi.stubEnv('OPENPROGRAM_STATE_DIR', stateDir);
  vi.stubEnv('OPENPROGRAM_BACKEND_URL', worker.httpUrl);
  turns = 0;
  active = { msg_id: '', execution_id: '' };
  client = new BackendClient(worker.wsUrl);
  client.connect();
  view = render();
  await vi.waitFor(() => expect(client.getState()).toBe('connected'), { interval: 10 });
});

afterEach(async () => {
  view.unmount();
  client.close();
  await worker.stop();
  vi.unstubAllEnvs();
  rmSync(stateDir, { recursive: true, force: true });
});

/** The transcript and the spinner as text, one line per row. */
const screen = async (): Promise<string> => {
  await view.settle();
  const rows = [...shown.committed, ...(shown.streaming ? [shown.streaming] : [])];
  return [
    ...rows.map((turn) => `${turn.role}: ${turn.blocks?.length
      ? turn.blocks.map((block) => (block.kind === 'tool' ? `[${block.call.tool} ${block.call.state}]` : block.text)).join('')
      : turn.text}`),
    ...(shown.spinner ? [`${SPINNER} ${shown.spinner}`] : []),
  ].join('\n');
};

const ack = (chat: Frame): Frame => {
  turns += 1;
  active = { msg_id: `m${turns}`, execution_id: `e${turns}` };
  sessionId = chat.session_id;
  return {
    type: 'chat_ack',
    data: {
      session_id: chat.session_id, msg_id: `m${turns}`, execution_id: `e${turns}`,
      status_version: 1, client_request_id: chat.client_request_id,
    },
  };
};
const text = (delta: string): Frame => ({
  type: 'chat_response',
  data: { ...active, type: 'stream_event', session_id: sessionId, event: { type: 'text', text: delta } },
});
const result = (content: string, identity = active): Frame => ({
  type: 'chat_response', data: { ...identity, type: 'result', session_id: sessionId, content },
});
const status = (executionId: string, value: string): Frame => ({
  type: 'execution.updated',
  execution: { execution_id: executionId, session_id: sessionId, status: value, status_version: 3 },
});
const loaded = (messages: Frame[], runTask: Frame | null = null): Frame => {
  if (runTask?.execution_id) active = { msg_id: runTask.msg_id, execution_id: runTask.execution_id };
  return {
    type: 'session_loaded',
    data: { id: sessionId, request_id: worker.sent('load_session').at(-1)?.request_id,
      active_branch_id: null, messages, run_task: runTask, run_active: !!runTask },
  };
};
const USER = { id: 'm1', role: 'user', content: 'first question' };

const say = async (words: string) => { await view.type(words); await view.type(KEYS.enter); };

/** Send a message, have it acknowledged and answered in part. */
const startTurn = async (partial = 'Partial answer') => {
  worker.onFrame = (frame, send) => { if (frame.action === 'chat') send(ack(frame)); };
  await say('first question');
  await vi.waitFor(() => expect(worker.sent('chat')).toHaveLength(1), { interval: 10 });
  if (partial) worker.send(text(partial));
  await vi.waitFor(async () => expect(await screen()).toContain(partial || SPINNER), { interval: 10 });
};

const restart = async (answer: (frame: Frame, send: (reply: Frame) => void) => void) => {
  await worker.stop();
  worker.onFrame = answer;
  await worker.start();
  await vi.waitFor(() => expect(worker.sent('load_session')).not.toHaveLength(0), { timeout: 5000, interval: 10 });
};

it('ends the turn and sends the queued message once when no run is named', async () => {
  await startTurn();
  await say('second question');
  expect(worker.sent('chat')).toHaveLength(1);

  await restart((frame, send) => {
    if (frame.action === 'load_session') send(loaded([USER]));
    if (frame.action === 'chat') send(ack(frame));
  });

  await vi.waitFor(() => expect(worker.sent('chat')).toHaveLength(1), { interval: 10 });
  expect(worker.sent('chat')[0]!.text).toBe('second question');
  let now = await screen();
  // The text that was on screen stays, marked as cut off.
  expect(now).toContain('Partial answer');
  expect(now).toContain(INTERRUPTED);

  worker.send(result('second answer'));
  worker.send(status('e2', 'completed'));
  await view.settle();
  now = await screen();
  expect(now).toContain('second answer');
  expect(now).not.toContain(SPINNER);
  expect(worker.sent('chat')).toHaveLength(1);
}, 15000);

it('shows a reply that was completed while the socket was closed, unmarked', async () => {
  await startTurn('Partial');
  await restart((frame, send) => {
    if (frame.action === 'load_session') {
      send(loaded([USER, { id: 'm1_reply', role: 'assistant', content: 'Partial and the rest' }]));
    }
  });
  await vi.waitFor(async () => expect(await screen()).toContain('Partial and the rest'), { interval: 10 });
  const now = await screen();
  expect(now).not.toContain(INTERRUPTED);
  expect(now).not.toContain(SPINNER);
  await say('next');
  await vi.waitFor(() => expect(worker.sent('chat')).toHaveLength(1), { interval: 10 });
}, 15000);

it('keeps the tool calls the stored text rows do not have', async () => {
  await startTurn('');
  worker.send({ type: 'chat_response', data: {
    ...active, type: 'stream_event', session_id: sessionId, event: { type: 'tool_use', tool: 'read', input: '{}', tool_call_id: 'c1' },
  } });
  worker.send(text('Partial'));
  await vi.waitFor(async () => expect(await screen()).toContain('assistant: [read running]Partial'), { interval: 10 });
  await restart((frame, send) => {
    if (frame.action === 'load_session') {
      send(loaded([USER, { id: 'm1_reply', role: 'assistant', content: 'Partial and more' }]));
    }
  });
  // The call has no result and none can come any more.
  await vi.waitFor(async () => expect(await screen()).toContain('assistant: [read unknown]Partial and more'), { interval: 10 });
}, 15000);

it.each(['before', 'after'] as const)('marks a stored partial reply when the replay %s the load says interrupted', async (order) => {
  await startTurn('Partial');
  const replay = () => ({
    type: 'execution.replay', execution_id: 'e1',
    data: { execution_id: 'e1', snapshot: { execution_id: 'e1', status: 'interrupted' } },
  });
  await restart((frame, send) => {
    if (frame.action !== 'load_session') return;
    if (order === 'before') send(replay());
    send(loaded([USER, { id: 'm1_reply', role: 'assistant', content: 'Partial' }]));
    if (order === 'after') send(replay());
  });
  await vi.waitFor(async () => expect(await screen()).toContain(INTERRUPTED), { interval: 10 });
  expect((await screen()).split(INTERRUPTED)).toHaveLength(2);
}, 15000);

it.each([true, false])('reads what changed since the last frame after a restart; everything when a row is not held here: %s', async (isHeld) => {
  await startTurn('Partial');
  await restart((frame, send) => {
    if (frame.action !== 'load_session') return;
    if (!frame.since) { send(loaded([USER, { id: 'm1_reply', role: 'assistant', content: 'Partial and the rest' }])); return; }
    const { messages: _messages, ...data } = loaded([]).data;
    send({ type: 'session_loaded', data: {
      ...data, request_id: frame.request_id, window: { head_id: 'm1_reply', revision: 1, stamp: 'record:9', before: null, after: null, start: 0, end: 1, total: 1 },
      turns: [{ id: 'm1', rows: [{ id: isHeld ? 'm1' : 'unknown', same: true }, {
        id: 'm1_reply', role: 'assistant', rowKind: 'assistant', status: 'done', content: 'Partial and the rest',
        blocks: [{ id: 'text:0', type: 'text', text: ' and the rest' }], kept: { blocks: 0, tools: 0, text: 7, changed: [] },
      }] }],
    } });
  });
  await vi.waitFor(async () => expect(await screen()).toBe('user: first question\nassistant: Partial and the rest'), { interval: 10 });
  expect(worker.sent('load_session').map((frame) => frame.since)).toEqual([{
    stamp: expect.stringMatching(/^record:/), first: 'm1', last: 'm1',
    replies: { m1_reply: { blocks: 1, last: 'text:0', text: 7, content: 7, thinking: 0 } },
  }, ...(isHeld ? [] : [undefined])]);
}, 15000);

it('reads the first page of another branch that goes on from the turns shown', async () => {
  const turn = (at: number, extra: Frame = {}) => ({ id: `t${at}`, rows: [
    { id: `t${at}`, role: 'user', rowKind: 'user', status: 'done', content: `question ${at}`, ...extra },
    { id: `r${at}`, role: 'assistant', rowKind: 'assistant', status: 'done', content: `answer ${at}`, blocks: [{ id: 'text:0', type: 'text', text: `answer ${at}` }] },
  ] });
  const page = (frame: Frame, branch: string, start: number, shownTurns: Frame[]) => ({ type: 'session_loaded', data: {
    id: sessionId, request_id: frame.request_id, active_branch_id: branch, run_task: null, run_active: false, turns: shownTurns,
    window: { head_id: null, revision: 5, stamp: 'record:5', before: null, after: null, start, end: start + shownTurns.length, total: start + shownTurns.length },
  } });
  await startTurn('One');
  await restart((frame, send) => { if (frame.action === 'load_session') send(page(frame, 'branch-1', 0, [turn(1), turn(2)])); });
  await vi.waitFor(async () => expect(await screen()).toContain('answer 2'), { interval: 10 });
  await restart((frame, send) => {
    if (frame.action !== 'load_session') return;
    send(frame.since
      ? page(frame, 'branch-2', 1, [{ id: 't2', rows: [{ id: 't2', same: true }, { id: 'r2', same: true }] }, turn(3)])
      : page(frame, 'branch-2', 0, [turn(1), turn(2), turn(3)]));
  });
  await vi.waitFor(async () => expect(await screen()).toBe([1, 2, 3].map((at) => `user: question ${at}\nassistant: answer ${at}`).join('\n')), { interval: 10 });
}, 15000);

it('shows a run continued after the restart to its end, then sends the queue', async () => {
  await startTurn('One');
  await say('second question');
  await say('third question');
  await restart((frame, send) => {
    if (frame.action === 'load_session') {
      send(loaded(
        [USER, { id: 'm1_reply', role: 'assistant', content: 'One, two' }],
        { msg_id: 'm1', execution_id: 'e1', status_version: 4 },
      ));
    }
  });
  await vi.waitFor(async () => expect(await screen()).toContain('One, two'), { interval: 10 });
  worker.send(text(', three'));
  await vi.waitFor(async () => expect(await screen()).toContain('One, two, three'), { interval: 10 });
  expect(worker.sent('chat')).toHaveLength(0);

  // The result comes before the execution's last frame. The queued message
  // starts between them; that frame must not end it and release the next one.
  worker.send(result('One, two, three'));
  await vi.waitFor(() => expect(worker.sent('chat')).toHaveLength(1), { interval: 10 });
  worker.send(status('e1', 'completed'));
  await view.settle();
  const now = await screen();
  expect(worker.sent('chat').map((chat) => chat.text)).toEqual(['second question']);
  expect(now).toContain('One, two, three');
  expect(now).toContain(SPINNER);
  expect(now).not.toContain(INTERRUPTED);
}, 15000);

it('attaches to the new turn that continues an interrupted one', async () => {
  await startTurn('Cut here');
  await say('second question');
  await restart((frame, send) => {
    if (frame.action === 'load_session') {
      send(loaded(
        [USER, { id: 'm1_reply', role: 'assistant', content: 'Cut here' }, { id: 'e1_user', role: 'user', content: 'Continue' }],
        { msg_id: 'e1_user', execution_id: 'e9', status_version: 1 },
      ));
    }
  });
  await vi.waitFor(async () => expect(await screen()).toContain('Continue'), { interval: 10 });
  worker.send(status('e1', 'interrupted'));
  worker.send(text('Went on'));
  await vi.waitFor(async () => expect(await screen()).toContain('Went on'), { interval: 10 });
  expect(worker.sent('chat')).toHaveLength(0);
  expect((await screen()).split('Cut here')).toHaveLength(2);

  // Esc stops the run that was attached.
  await view.type(KEYS.escape);
  await vi.waitFor(() => expect(worker.sent('execution.cancel')).toHaveLength(1), { interval: 10 });
  expect(worker.sent('execution.cancel')[0]!.execution_id).toBe('e9');
  worker.send(status('e9', 'cancelled'));
  await vi.waitFor(() => expect(worker.sent('chat')).toHaveLength(1), { interval: 10 });
}, 15000);

it('attaches when the restarted Worker continues the turn after the load', async () => {
  await startTurn('One');
  let running = false;
  await restart((frame, send) => {
    if (frame.action === 'load_session') {
      send(loaded(
        [USER, { id: 'm1_reply', role: 'assistant', content: 'One' }],
        running ? { msg_id: 'm1', execution_id: 'e1', status_version: 5 } : null,
      ));
    }
  });
  await vi.waitFor(async () => expect(await screen()).not.toContain(SPINNER), { interval: 10 });
  running = true;
  worker.send({ type: 'running_task', data: { session_id: sessionId, msg_id: 'm1', execution_id: 'e1' } });
  await vi.waitFor(() => expect(worker.sent('load_session')).toHaveLength(2), { interval: 10 });
  await view.settle();
  expect(await screen()).toContain(SPINNER);
  worker.send(text(' two'));
  worker.send(result('One two'));
  worker.send(status('e1', 'completed'));
  await vi.waitFor(async () => expect(await screen()).toContain('One two'), { interval: 10 });
  expect(await screen()).not.toContain(SPINNER);
}, 15000);

it('ends the turn when the run the load named ended while the load was in flight', async () => {
  await startTurn('One');
  let running = true;
  await restart((frame, send) => {
    if (frame.action !== 'load_session') return;
    send(loaded(
      [USER, { id: 'm1_reply', role: 'assistant', content: running ? 'One' : 'One two' }],
      running ? { msg_id: 'm1', execution_id: 'e1', status_version: 5 } : null,
    ));
    if (!running) return;
    running = false;
    send({ type: 'running_task_clear', data: { session_id: sessionId, msg_id: 'm1', execution_id: 'e1' } });
  });
  await vi.waitFor(async () => expect(await screen()).toContain('One two'), { interval: 10 });
  const now = await screen();
  expect(now).not.toContain(SPINNER);
  expect(now).not.toContain(INTERRUPTED);
}, 15000);

/** What a Worker of this release announces. */
const REPEATS: Frame = {
  type: 'worker_capabilities', data: { cancel_ignores_version: true, cancel_by_request: true },
  server: { capabilities: ['repeat_send'] },
};
/** The text in the input, as the client stores it. */
const draft = () => getDraft(JSON.stringify([sessionId]));

/** A Worker that keeps what it admitted across connections, as the real one
 *  does: a repeated send is answered `request_admitted`. */
const keeping = () => {
  const turns: { requestId: string; text: string; reply: string | null }[] = [];
  const answer = (frame: Frame, send: (reply: Frame) => void) => {
    if (frame.action === 'load_session') {
      if (!turns.length) {
        send({ type: 'operation_error', data: {
          action: 'load_session', code: 'session_not_found', session_id: frame.session_id, request_id: frame.request_id,
        } });
        return;
      }
      const running = turns.findIndex((turn) => turn.reply === null);
      send({ type: 'session_loaded', data: {
        id: sessionId, request_id: frame.request_id, active_branch_id: null, run_active: running >= 0,
        messages: turns.flatMap((turn, i) => [
          { id: `m${i + 1}`, role: 'user', content: turn.text },
          ...(turn.reply === null ? [] : [{ id: `m${i + 1}_reply`, role: 'assistant', content: turn.reply }]),
        ]),
        run_task: running < 0 ? null : { msg_id: `m${running + 1}`, execution_id: `e${running + 1}`, status_version: 2 },
      } });
    }
    if (frame.action !== 'chat') return;
    sessionId = frame.session_id;
    const known = turns.findIndex((turn) => turn.requestId === frame.client_request_id);
    if (known >= 0) {
      send({ type: 'chat_response', data: {
        type: 'error', code: 'request_admitted', content: 'This message was already sent; it is not started twice.',
        session_id: sessionId, client_request_id: frame.client_request_id, execution_id: `e${known + 1}`,
        original_msg_id: `m${known + 1}`, status: turns[known]!.reply === null ? 'running' : 'completed', status_version: 2,
      } });
      return;
    }
    turns.push({ requestId: frame.client_request_id, text: frame.text, reply: null });
    send({ type: 'chat_ack', data: {
      session_id: sessionId, msg_id: `m${turns.length}`, execution_id: `e${turns.length}`,
      client_request_id: frame.client_request_id,
    } });
  };
  /** The turn ends; the connection that is open hears it. */
  const finish = (index: number, reply: string) => {
    turns[index]!.reply = reply;
    worker.send(result(reply, { msg_id: `m${index + 1}`, execution_id: `e${index + 1}` }));
    worker.send(status(`e${index + 1}`, 'completed'));
  };
  return { turns, answer, finish };
};

it.each([
  ['before the send reached the Worker', 'unread'],
  ['after it was admitted and before the ack', 'running'],
  ['after its turn ended', 'ended'],
])('has one message and one reply when the connection was lost %s', async (_when, lost) => {
  const kept = keeping();
  worker.greeting = [REPEATS];
  worker.drop();
  await vi.waitFor(() => expect(client.hasCapability('repeat_send')).toBe(true), { timeout: 5000, interval: 10 });
  let first = true;
  worker.onFrame = (frame, send) => {
    if (frame.action !== 'chat' || !first) { kept.answer(frame, send); return; }
    first = false;
    sessionId = frame.session_id;
    // The answer goes nowhere.
    if (lost !== 'unread') kept.answer(frame, () => {});
    if (lost === 'ended') kept.turns[0]!.reply = 'first answer';
    worker.drop();
  };
  await say('first question');
  await say('second question');
  if (lost !== 'ended') {
    await vi.waitFor(() => expect(worker.sent('chat')).toHaveLength(2), { timeout: 5000, interval: 10 });
    await vi.waitFor(async () => expect(await screen()).toBe(`user: first question\n${SPINNER} Thinking`), { interval: 10 });
    kept.finish(0, 'first answer');
  }
  await vi.waitFor(() => expect(kept.turns).toHaveLength(2), { timeout: 5000, interval: 10 });
  kept.finish(1, 'second answer');
  await view.settle();
  expect(await screen()).toBe([
    'user: first question', 'assistant: first answer', 'user: second question', 'assistant: second answer',
  ].join('\n'));
  // The same send twice, each transmission under its own id, then the queued one.
  const [send, repeat, queued] = worker.sent('chat');
  expect(repeat).toEqual({ ...send, request_id: expect.any(String) });
  expect(new Set([send!.request_id, repeat!.request_id, send!.client_request_id]).size).toBe(3);
  expect(queued!.client_request_id).not.toBe(send!.client_request_id);
  expect(worker.sent('chat')).toHaveLength(3);
  expect(draft()).toBe('');
}, 15000);

it.each([
  ['before the send reached the Worker', 'unread', 'Not sent: the connection closed before the Worker had the message.'],
  ['after it was admitted and before the ack', 'running', 'this message may have arrived'],
  ['after its turn ended', 'ended', 'this message may have arrived'],
])('gives the text back to a Worker without repeat_send when the connection was lost %s', async (_when, lost, reason) => {
  const kept = keeping();
  let first = true;
  worker.onFrame = (frame, send) => {
    if (frame.action !== 'chat' || !first) { kept.answer(frame, send); return; }
    first = false;
    sessionId = frame.session_id;
    if (lost !== 'unread') kept.answer(frame, () => {});
    if (lost === 'ended') kept.turns[0]!.reply = 'first answer';
    worker.drop();
  };
  await say('first question');
  await view.type('typed since');
  await vi.waitFor(async () => expect(await screen()).toContain(reason), { timeout: 5000, interval: 10 });
  await vi.waitFor(() => expect(draft()).toBe('first question\ntyped since'), { interval: 10 });
  expect(worker.sent('chat')).toHaveLength(1);
  if (lost === 'running') {
    // The turn it may have started is shown to its end.
    expect(await screen()).toContain(SPINNER);
    kept.finish(0, 'first answer');
  }
  await vi.waitFor(async () => expect(await screen()).not.toContain(SPINNER), { interval: 10 });
  const now = await screen();
  expect(now.split('user: first question')).toHaveLength(lost === 'unread' ? 1 : 2);
  expect(now.split('assistant: first answer')).toHaveLength(lost === 'unread' ? 1 : 2);
  expect(worker.sent('chat')).toHaveLength(1);
}, 15000);

it('does not keep a repeat for a later Worker, which may not recognise it', async () => {
  const kept = keeping();
  worker.greeting = [REPEATS];
  worker.onFrame = (frame, send) => {
    if (frame.action !== 'chat') { kept.answer(frame, send); return; }
    sessionId = frame.session_id;
    worker.drop();
  };
  const socket = () => (client as unknown as { ws: { readyState: number } }).ws;
  // The connection is closing when its Worker's announcement is read.
  client.on((frame) => {
    if (frame.type === 'worker_capabilities') Object.defineProperty(socket(), 'readyState', { value: 2, configurable: true });
  });
  view.unmount();
  view = render();
  await say('first question');
  await vi.waitFor(() => expect(worker.sent('chat')).toHaveLength(1), { interval: 10 });
  await vi.waitFor(() => expect(socket()?.readyState).toBe(2), { timeout: 5000, interval: 10 });
  worker.greeting = [];
  worker.drop();
  await vi.waitFor(() => expect(draft()).toBe('first question'), { timeout: 5000, interval: 10 });
  await vi.waitFor(() => expect(client.getState()).toBe('connected'), { timeout: 5000, interval: 10 });
  await view.settle();
  expect(worker.sent('chat')).toHaveLength(1);
}, 15000);

it('writes a message three times at most, then gives it back', async () => {
  worker.greeting = [REPEATS];
  worker.onFrame = (frame) => {
    if (frame.action !== 'chat') return;
    sessionId = frame.session_id;
    worker.drop();
  };
  await say('first question');
  await vi.waitFor(async () => expect(await screen()).toContain('this message may have arrived'), { timeout: 8000, interval: 10 });
  await vi.waitFor(() => expect(draft()).toBe('first question'), { interval: 10 });
  expect(worker.sent('chat')).toHaveLength(3);
  expect(new Set(worker.sent('chat').map((chat) => chat.client_request_id)).size).toBe(1);
  expect(await screen()).not.toContain(SPINNER);
}, 15000);

it.each([
  ['session_deleted', 'This conversation was deleted, so the message was not sent.'],
  ['send_not_saved', 'The first attempt to send this message was not saved. Send it again.'],
  ['run_active', 'A turn is already running.'],
])('gives a message refused with %s back with the reason', async (code, reason) => {
  const kept = keeping();
  worker.onFrame = (frame, send) => {
    if (frame.action !== 'chat') { kept.answer(frame, send); return; }
    sessionId = frame.session_id;
    if (code === 'run_active') kept.turns.push({ requestId: 'other', text: 'from another client', reply: null });
    send({ type: 'chat_response', data: {
      type: 'error', code, content: reason, session_id: sessionId, client_request_id: frame.client_request_id,
      ...(code === 'send_not_saved' ? {
        execution_id: 'e1', original_msg_id: 'm1', status: 'failed', status_version: 6,
      } : {}),
    } });
  };
  await say('first question');
  await vi.waitFor(() => expect(draft()).toBe('first question'), { interval: 10 });
  await vi.waitFor(async () => expect(await screen()).toContain(`Not sent: ${reason}`), { interval: 10 });
  const now = await screen();
  expect(now).not.toContain('user: first question');
  // The turn that holds the conversation is shown.
  expect(now.includes(SPINNER)).toBe(code === 'run_active');
  expect(now.includes('from another client')).toBe(code === 'run_active');
  if (code === 'send_not_saved') {
    expect(worker.sent('chat')).toHaveLength(1);
    await view.type(KEYS.enter);
    await vi.waitFor(() => expect(worker.sent('chat')).toHaveLength(2), { interval: 10 });
    expect(worker.sent('chat')[1]!.client_request_id).not.toBe(worker.sent('chat')[0]!.client_request_id);
  }
}, 15000);

const twice = async (key: string) => { await view.type(key); await view.type(key); };

it.each(['ctrl-c', '/exit'])('leaves with %s while a send is unanswered, lost or waits for a connection', async (how) => {
  const leave = async () => {
    if (how === '/exit') await say('/exit');
    else await twice('\x03');
    await vi.waitFor(() => expect(view.exited()).toBe(true), { interval: 10 });
  };
  // Unanswered on a live connection: the stop is sent, and the client leaves.
  worker.greeting = [REPEATS];
  worker.drop();
  await vi.waitFor(() => expect(client.hasCapability('repeat_send')).toBe(true), { timeout: 5000, interval: 10 });
  await say('first question');
  await vi.waitFor(() => expect(worker.sent('chat')).toHaveLength(1), { interval: 10 });
  sessionId = worker.sent('chat')[0]!.session_id;
  await say('second question');
  await leave();
  expect(draft()).toBe('second question');
  view.unmount();

  // Lost, with no Worker to ask.
  view = render();
  await view.settle();
  await say('third question');
  await vi.waitFor(() => expect(worker.sent('chat')).toHaveLength(2), { interval: 10 });
  await worker.stop();
  await vi.waitFor(() => expect(client.getState()).not.toBe('connected'), { interval: 10 });
  await leave();
  // Its conversation may not exist: the next new one gets the text.
  expect(getDraft(JSON.stringify([null, null]))).toBe('third question');
  setDraft(JSON.stringify([null, null]), '');
  view.unmount();

  // Never written: it is kept as a draft and not sent by a later connection.
  view = render();
  await say('fourth question');
  await leave();
  expect(getDraft(JSON.stringify([null, null]))).toBe('fourth question');
  view.unmount();
  if (how === 'ctrl-c') await worker.start();
  else worker.received = [];
  await new Promise((resolve) => setTimeout(resolve, 300));
  if (how === 'ctrl-c') expect(worker.sent('chat')).toHaveLength(0);
}, 20000);

it('gives an unanswered message back at Ctrl-C without a connection, and does not send it later', async () => {
  await say('first question');
  await vi.waitFor(() => expect(worker.sent('chat')).toHaveLength(1), { interval: 10 });
  sessionId = worker.sent('chat')[0]!.session_id;
  await worker.stop();
  await vi.waitFor(() => expect(client.getState()).not.toBe('connected'), { interval: 10 });
  await view.type('\x03');
  await vi.waitFor(() => expect(draft()).toBe('first question'), { interval: 10 });
  expect(await screen()).toContain('this message may have arrived');
  expect(await screen()).not.toContain(SPINNER);

  await new Promise((resolve) => setTimeout(resolve, 900));
  await view.type(KEYS.enter);
  await view.type('\x03');
  await vi.waitFor(async () => expect(await screen()).toContain('Not sent: there was no connection.'), { interval: 10 });
  worker.greeting = [REPEATS];
  await worker.start();
  await vi.waitFor(() => expect(client.getState()).toBe('connected'), { timeout: 6000, interval: 10 });
  await view.settle();
  expect(worker.sent('chat')).toHaveLength(0);
  await vi.waitFor(() => expect(draft()).toBe('first question'), { interval: 10 });
}, 15000);

const undecided = (messages: Frame[]): Frame => {
  const frame = loaded(messages);
  frame.data.restart_undecided = true;
  return frame;
};
const runState = (runTask: Frame | null, extra: Frame = {}): Frame => ({
  type: 'run_state', data: { session_id: sessionId, run_active: runTask !== null, run_task: runTask, run_seq: 9, ...extra },
});

it('holds the queue until the continued turn has ended', async () => {
  await startTurn('One');
  await say('second question');
  let phase = 'undecided';
  await restart((frame, send) => {
    if (frame.action === 'chat') send(ack(frame));
    if (frame.action !== 'load_session') return;
    if (phase === 'undecided') send(undecided([USER, { id: 'm1_reply', role: 'assistant', content: 'One' }]));
    else send(loaded([USER, { id: 'm1_reply', role: 'assistant', content: 'One' }], { msg_id: 'm1', execution_id: 'e1' }));
  });
  await vi.waitFor(async () => expect(await screen()).not.toContain(SPINNER), { interval: 10 });
  expect(worker.sent('chat')).toHaveLength(0);
  phase = 'continued';
  worker.send(runState({ msg_id: 'm1', execution_id: 'e1' }));
  await vi.waitFor(async () => expect(await screen()).toContain(SPINNER), { interval: 10 });
  worker.send(text(', two'));
  await view.settle();
  expect(worker.sent('chat')).toHaveLength(0);
  worker.send(result('One, two'));
  worker.send(status('e1', 'completed'));
  await vi.waitFor(() => expect(worker.sent('chat')).toHaveLength(1), { interval: 10 });
  expect(worker.sent('chat')[0]!.text).toBe('second question');
  expect(await screen()).toContain('One, two');
}, 15000);

it('sends the queue when the restart does not continue the turn', async () => {
  await startTurn('One');
  await say('second question');
  let answer = undecided;
  await restart((frame, send) => {
    if (frame.action === 'chat') send(ack(frame));
    if (frame.action === 'load_session') send(answer([USER]));
  });
  await view.settle();
  worker.send(runState(null, { restart_undecided: true }));
  await view.settle();
  expect(worker.sent('chat')).toHaveLength(0);
  answer = loaded;
  worker.send(runState(null));
  await vi.waitFor(() => expect(worker.sent('chat')).toHaveLength(1), { interval: 10 });
  await view.settle();
  expect(worker.sent('chat').map((chat) => chat.text)).toEqual(['second question']);
}, 15000);

it.each([
  ['does not go on', false],
  ['is still undecided', true],
])('ends a run named by a load before the Worker had looked for it, when it %s', async (_how, waits) => {
  await startTurn('One');
  await say('second question');
  let answer = (messages: Frame[]) => loaded(messages, { msg_id: 'm1', execution_id: 'e1' });
  await restart((frame, send) => {
    if (frame.action === 'chat') send(ack(frame));
    if (frame.action === 'load_session') send(answer([USER]));
  });
  await view.settle();
  expect(await screen()).toContain(SPINNER);
  expect(worker.sent('chat')).toHaveLength(0);
  answer = waits ? undecided : loaded;
  worker.send(runState(null, waits ? { restart_undecided: true } : {}));
  if (waits) {
    await vi.waitFor(async () => expect(await screen()).not.toContain(SPINNER), { interval: 10 });
    expect(worker.sent('chat')).toHaveLength(0);
    answer = loaded;
    worker.send(runState(null));
  }
  await vi.waitFor(() => expect(worker.sent('chat')).toHaveLength(1), { interval: 10 });
  expect(worker.sent('chat')[0]!.text).toBe('second question');
}, 15000);

it('reads the conversation again when the decision overtook the load that names a run', async () => {
  await startTurn('One');
  await say('second question');
  let first = true;
  await restart((frame, send) => {
    if (frame.action === 'chat') send(ack(frame));
    if (frame.action !== 'load_session') return;
    if (first) send(runState(null));
    const reply = loaded([USER], first ? { msg_id: 'm1', execution_id: 'e1' } : null);
    reply.data.run_seq = first ? 5 : 10;
    first = false;
    send(reply);
  });
  await vi.waitFor(() => expect(worker.sent('chat')).toHaveLength(1), { interval: 10 });
}, 15000);

it('sends a message typed during the wait at once, and the queue after it', async () => {
  await startTurn('One');
  await say('second question');
  await restart((frame, send) => {
    if (frame.action === 'chat') send(ack(frame));
    if (frame.action === 'load_session') send(undecided([USER]));
  });
  await vi.waitFor(async () => expect(await screen()).not.toContain(SPINNER), { interval: 10 });
  await say('by hand');
  expect(worker.sent('chat').map((chat) => chat.text)).toEqual(['by hand']);
  worker.send(result('answer'));
  await vi.waitFor(() => expect(worker.sent('chat')).toHaveLength(2), { interval: 10 });
  expect(worker.sent('chat')[1]!.text).toBe('second question');
}, 15000);

it.each(['ctrl-c', '/exit'])('leaves with %s while the queue is held, and keeps the queued text', async (how) => {
  await startTurn('One');
  await say('second question');
  await restart((frame, send) => { if (frame.action === 'load_session') send(undecided([USER])); });
  await vi.waitFor(async () => expect(await screen()).not.toContain(SPINNER), { interval: 10 });
  if (how === '/exit') await say('/exit');
  else await twice('\x03');
  await vi.waitFor(() => expect(view.exited()).toBe(true), { interval: 10 });
  expect(worker.sent('chat')).toHaveLength(0);
  expect(draft()).toBe('second question');
}, 15000);

it('asks for the decision again when it was not heard', async () => {
  view.unmount();
  vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
  try {
    view = render();
    await startTurn('One');
    await say('second question');
    let answer = undecided;
    await restart((frame, send) => {
      if (frame.action === 'load_session') send(answer([USER]));
      if (frame.action === 'get_run_state') send(runState(null));
    });
    await vi.waitFor(async () => expect(await screen()).not.toContain(SPINNER), { interval: 10 });
    answer = loaded;
    expect(worker.sent('chat')).toHaveLength(0);
    vi.advanceTimersByTime(15_000);
    await vi.waitFor(() => expect(worker.sent('chat')).toHaveLength(1), { interval: 10 });
  } finally { vi.useRealTimers(); }
}, 15000);

it('does not end a message sent while the socket was closed', async () => {
  await startTurn('Answer');
  worker.send(result('Answer'));
  worker.send(status('e1', 'completed'));
  await vi.waitFor(async () => expect(await screen()).not.toContain(SPINNER), { interval: 10 });
  await worker.stop();
  await vi.waitFor(() => expect(client.getState()).not.toBe('connected'), { interval: 10 });
  await say('typed offline');
  worker.onFrame = (frame, send) => {
    if (frame.action === 'chat') send(ack(frame));
    // The load was read before the message was admitted, and answered after.
    if (frame.action === 'load_session') {
      setTimeout(() => send(loaded([USER, { id: 'm1_reply', role: 'assistant', content: 'Answer' }])), 150);
    }
  };
  await worker.start();
  await vi.waitFor(() => expect(worker.sent('chat')).toHaveLength(1), { timeout: 5000, interval: 10 });
  await new Promise((resolve) => setTimeout(resolve, 300));
  const now = await screen();
  expect(now).toContain('typed offline');
  expect(now).toContain(SPINNER);
  expect(worker.sent('chat')).toHaveLength(1);
}, 15000);

it('keeps text that arrives together with the load reply', async () => {
  await startTurn('One');
  await restart((frame, send) => {
    if (frame.action !== 'load_session') return;
    // Both frames are handled before the screen renders again. The Worker holds
    // a conversation's text back while it reads the conversation.
    send(loaded(
      [USER, { id: 'm1_reply', role: 'assistant', content: 'One' }],
      { msg_id: 'm1', execution_id: 'e1', status_version: 4 },
    ));
    send(text(', two'));
  });
  await vi.waitFor(async () => expect(await screen()).toContain('One, two'), { interval: 10 });
}, 15000);

it('sends the queue when the operation the load named instead of the turn ends', async () => {
  await startTurn('One');
  await say('second question');
  let running = true;
  await restart((frame, send) => {
    if (frame.action !== 'load_session') return;
    // Another client's rewind: it has no execution and sends no result.
    send(loaded(
      [USER, { id: 'm1_reply', role: 'assistant', content: 'One' }],
      running ? { msg_id: 'op1', execution_id: '', op_kind: 'rewind', op_id: 'op1' } : null,
    ));
  });
  await view.settle();
  expect(worker.sent('chat')).toHaveLength(0);
  running = false;
  // The end of another conversation's turn is not the end of this operation.
  worker.send({ type: 'chat_response', data: { type: 'result', session_id: 'other', content: 'elsewhere' } });
  worker.send({ type: 'running_task_clear', data: { session_id: sessionId, msg_id: 'op1' } });
  await vi.waitFor(() => expect(worker.sent('chat')).toHaveLength(1), { interval: 10 });
}, 15000);

it('asks again when the restarted Worker could not read the conversation', async () => {
  await startTurn('One');
  await say('second question');
  let failures = 1;
  await restart((frame, send) => {
    if (frame.action !== 'load_session') return;
    if (failures-- > 0) {
      send({ type: 'operation_error', data: {
        action: 'load_session', code: 'session_read_failed', session_id: sessionId, retryable: true,
        request_id: frame.request_id,
      } });
    } else send(loaded([USER]));
  });
  await vi.waitFor(() => expect(worker.sent('chat')).toHaveLength(1), { timeout: 5000, interval: 10 });
  expect(worker.sent('load_session')).toHaveLength(2);
}, 15000);

it('leaves Ctrl-C to exit after a restart ended a /compact', async () => {
  await startTurn('One');
  worker.send(result('One'));
  worker.send(status('e1', 'completed'));
  worker.send({ type: 'chat_response', data: {
    type: 'compaction_started', session_id: sessionId, user_initiated: true, op_id: 'op1',
  } });
  await vi.waitFor(async () => expect(await screen()).toContain('Compacting context'), { interval: 10 });
  await restart((frame, send) => {
    if (frame.action === 'load_session') send(loaded([USER, { id: 'm1_reply', role: 'assistant', content: 'One' }]));
  });
  await vi.waitFor(async () => expect(await screen()).not.toContain(SPINNER), { interval: 10 });
  await view.type('\x03');
  await view.settle();
  expect(worker.sent('operation.cancel')).toHaveLength(0);
}, 15000);

/** Mount the client with a clock the test moves, for waits of minutes. */
const withClock = async (run: () => Promise<void>) => {
  view.unmount();
  vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval', 'Date'] });
  try {
    view = render();
    await run();
  } finally { vi.useRealTimers(); }
};
/** Let the time pass in steps, so that a ping can be answered in between. */
const pass = async (seconds: number) => {
  for (let passed = 0; passed < seconds; passed += 5) {
    vi.advanceTimersByTime(5000);
    await new Promise((resolve) => setTimeout(resolve, 2));
  }
};
const WAITING = `${SPINNER} Waiting for the Worker`;

it('says that a message on an open connection has no answer yet, until the ack comes', async () => {
  await withClock(async () => {
    await say('first question');
    await vi.waitFor(() => expect(worker.sent('chat')).toHaveLength(1), { interval: 10 });
    expect(await screen()).toContain(`${SPINNER} Thinking`);
    await pass(30);
    expect(await screen()).toContain(WAITING);
    worker.send(ack(worker.sent('chat')[0]!));
    await vi.waitFor(async () => expect(await screen()).toContain(`${SPINNER} Thinking`), { interval: 10 });
    // An answered message waits for its reply without a limit.
    await pass(200);
    expect(await screen()).toBe(`user: first question\n${SPINNER} Thinking`);
    expect(worker.sent('chat')).toHaveLength(1);
  });
}, 20000);

it.each([
  ['never stored it', false],
  ['answers late', true],
])('gives a message back after two minutes without an answer on an open connection, when the Worker %s', async (_how, late) => {
  const kept = keeping();
  await withClock(async () => {
    worker.onFrame = (frame, send) => {
      if (frame.action === 'chat') sessionId = frame.session_id;
      // A Worker handles the commands of a connection one after the other.
      if (frame.action === 'load_session' && late) kept.answer(worker.sent('chat')[0]!, send);
      if (frame.action === 'load_session') kept.answer(frame, send);
    };
    await say('first question');
    await vi.waitFor(() => expect(worker.sent('chat')).toHaveLength(1), { interval: 10 });
    const connection = (client as unknown as { ws: unknown }).ws;
    await pass(110);
    expect(await screen()).toContain(WAITING);
    await pass(25);
    await vi.waitFor(() => expect(draft()).toBe('first question'), { interval: 10 });
    const now = await screen();
    expect(now).toContain('The Worker did not answer within two minutes');
    expect(now).not.toContain('no longer exists');
    expect(now.includes(`${SPINNER} Thinking`)).toBe(late);
    expect(now.includes('user: first question')).toBe(late);
    // The connection answers its pings, so it stays and nothing is repeated.
    expect((client as unknown as { ws: unknown }).ws).toBe(connection);
    expect(worker.sent('chat')).toHaveLength(1);
  });
}, 20000);

it.each([
  ['', 0],
  [', found after a sleep of the computer', 600_000],
])('replaces an open connection that is dead and repeats the message on the next one%s', async (_when, slept) => {
  const kept = keeping();
  worker.greeting = [REPEATS];
  worker.onFrame = kept.answer;
  worker.drop();
  await vi.waitFor(() => expect(client.hasCapability('repeat_send')).toBe(true), { timeout: 5000, interval: 10 });
  await withClock(async () => {
    await view.settle();
    worker.freeze();
    await say('first question');
    vi.setSystemTime(Date.now() + slept);
    await pass(60);
    await vi.waitFor(() => expect(kept.turns).toHaveLength(1), { timeout: 5000, interval: 10 });
    await vi.waitFor(async () => expect(await screen()).toBe(`user: first question\n${SPINNER} Thinking`), { interval: 10 });
    expect(draft()).toBe('');
    kept.finish(0, 'first answer');
    await vi.waitFor(async () => expect(await screen()).toBe('user: first question\nassistant: first answer'), { interval: 10 });
  });
}, 20000);

it('says no longer that there is no answer once the ack comes after the first text', async () => {
  await withClock(async () => {
    await say('first question');
    await vi.waitFor(() => expect(worker.sent('chat')).toHaveLength(1), { interval: 10 });
    await pass(30);
    await view.settle();
    expect(shown.detail).toContain('no answer to this message yet');
    const answer = ack(worker.sent('chat')[0]!);
    const first = text('Partial');
    first.data.client_request_id = worker.sent('chat')[0]!.client_request_id;
    worker.send(first);
    await vi.waitFor(async () => expect(await screen()).toContain(`${SPINNER} Streaming`), { interval: 10 });
    worker.send(answer);
    await vi.waitFor(() => expect(shown.detail ?? '').not.toContain('no answer'), { interval: 10 });
    expect(await screen()).toContain(`${SPINNER} Streaming`);
  });
}, 20000);

it('does not go back to a conversation that was left while its message had no answer', async () => {
  const kept = keeping();
  await withClock(async () => {
    worker.onFrame = (frame, send) => {
      if (frame.action === 'chat') sessionId = frame.session_id;
      if (frame.action === 'load_session') { kept.answer(worker.sent('chat')[0]!, () => {}); kept.answer(frame, send); }
    };
    await say('first question');
    await vi.waitFor(() => expect(worker.sent('chat')).toHaveLength(1), { interval: 10 });
    // The command palette opens while a message waits.
    await view.type('\x0b');
    await view.type('new');
    await view.type(KEYS.enter);
    await vi.waitFor(async () => expect(await screen()).not.toContain('user: first question'), { interval: 10 });
    // The new conversation is where the text can be found again.
    expect(await screen()).toContain('The Worker had not answered this message yet');
    await pass(135);
    await view.settle();
    await vi.waitFor(() => expect(getDraft(JSON.stringify([null, null]))).toContain('first question'), { interval: 10 });
    expect(worker.sent('load_session')).toHaveLength(0);
    expect(await screen()).not.toContain('user: first question');
    expect(await screen()).not.toContain(SPINNER);
  });
}, 20000);

it('gives a lost message back in the end although each next connection dies as well', async () => {
  const kept = keeping();
  await withClock(async () => {
    worker.onFrame = (frame) => {
      if (frame.action === 'chat') { sessionId = frame.session_id; worker.drop(); }
      // Connected, then blocked: no announcement, no answer, no pong.
      if (frame.action === 'load_session') worker.freeze();
    };
    await say('first question');
    await vi.waitFor(() => expect(worker.sent('load_session')).toHaveLength(1), { timeout: 5000, interval: 10 });
    for (let i = 0; i < 6; i += 1) {
      const before = worker.sent('load_session').length;
      await pass(30);
      // The client connects again after 0.2 s of real time.
      await vi.waitFor(() => expect(worker.sent('load_session').length).toBeGreaterThan(before), { timeout: 400, interval: 10 }).catch(() => undefined);
    }
    await vi.waitFor(async () => expect(await screen()).toContain('this message may have arrived'), { interval: 10 });
    await vi.waitFor(() => expect(draft()).toBe('first question'), { interval: 10 });
    expect(kept.turns).toHaveLength(0);
  });
}, 20000);

it('keeps the exact owner when a stale or anonymous response arrives after reattachment', async () => {
  await startTurn('One');
  await say('second question');
  await restart((frame, send) => {
    if (frame.action !== 'load_session') return;
    const reply = loaded([USER, { id: 'm1_reply', role: 'assistant', content: 'One' }], {
      msg_id: 'm1', execution_id: 'e1', status_version: 7,
    });
    reply.data.request_id = frame.request_id;
    send(reply);
  });
  await vi.waitFor(async () => expect(await screen()).toContain(SPINNER), { interval: 10 });
  worker.send({ type: 'chat_response', data: { type: 'result', session_id: sessionId, content: 'anonymous' } });
  worker.send({ type: 'chat_response', data: {
    type: 'result', session_id: sessionId, execution_id: 'e1', msg_id: 'old', content: 'unrelated',
  } });
  worker.send({ type: 'running_task_clear', data: { session_id: sessionId } });
  worker.send(runState(null, { request_id: 'previous-read' }));
  await view.settle();
  expect(worker.sent('chat')).toHaveLength(0);
  expect(await screen()).not.toMatch(/anonymous|unrelated/);
  await view.type(KEYS.escape);
  await vi.waitFor(() => expect(worker.sent('execution.cancel')).toMatchObject([
    { execution_id: 'e1', expected_version: 7 },
  ]), { interval: 10 });
  worker.send(result('One complete'));
  await vi.waitFor(() => expect(worker.sent('chat')).toHaveLength(1), { interval: 10 });
  expect(worker.sent('chat')[0]!.text).toBe('second question');
}, 15000);

it('does not repeat a stopped send even when only a later Worker can cancel by request', async () => {
  await say('first question');
  await vi.waitFor(() => expect(worker.sent('chat')).toHaveLength(1), { interval: 10 });
  sessionId = worker.sent('chat')[0]!.session_id;
  await view.type(KEYS.escape);
  worker.greeting = [REPEATS];
  await restart((frame, send) => {
    if (frame.action === 'load_session') send({ type: 'operation_error', data: {
      action: 'load_session', code: 'session_not_found', session_id: sessionId, request_id: frame.request_id,
    } });
  });
  await vi.waitFor(() => expect(client.hasCapability('repeat_send')).toBe(true), { interval: 10 });
  await view.settle();
  expect(worker.sent('chat')).toHaveLength(0);
  expect(await screen()).not.toContain(SPINNER);
}, 15000);

it('returns only the exact unsaved send after a queued receipt and requires a new explicit send', async () => {
  await say('first question');
  await vi.waitFor(() => expect(worker.sent('chat')).toHaveLength(1), { interval: 10 });
  const first = worker.sent('chat')[0]!;
  sessionId = first.session_id;
  const receipt = {
    type: 'error', session_id: sessionId, client_request_id: first.client_request_id,
    msg_id: 'receipt-id', execution_id: 'queued-e', original_msg_id: 'queued-m',
  };
  worker.send({ type: 'chat_response', data: {
    ...receipt, code: 'request_admitted', status: 'queued', status_version: 5,
  } });
  await vi.waitFor(() => expect(worker.sent('get_run_state')).toHaveLength(1), { interval: 10 });
  const failure = {
    ...receipt, code: 'send_not_saved', status: 'failed', status_version: 6,
    content: 'The first attempt to send this message was not saved. Send it again.',
  };
  for (const stale of [
    { client_request_id: 'other' }, { session_id: 'other' }, { execution_id: 'other' },
    { original_msg_id: 'other' }, { status_version: 3 },
  ]) worker.send({ type: 'chat_response', data: { ...failure, ...stale } });
  await view.settle();
  expect(await screen()).toContain(SPINNER);
  expect(draft()).toBe('');
  worker.send({ type: 'chat_response', data: failure });
  await vi.waitFor(() => expect(draft()).toBe('first question'), { interval: 10 });
  expect(await screen()).not.toContain(SPINNER);
  expect(worker.sent('chat')).toHaveLength(1);
  await view.type(KEYS.enter);
  await vi.waitFor(() => expect(worker.sent('chat')).toHaveLength(2), { interval: 10 });
  expect(worker.sent('chat')[1]!.client_request_id).not.toBe(first.client_request_id);
  worker.send({ type: 'chat_response', data: failure });
  await view.settle();
  expect(await screen()).toContain(SPINNER);
  expect(draft()).toBe('');
}, 15000);
