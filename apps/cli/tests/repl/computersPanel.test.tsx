/** /computers and /continue-on: what differs is shown and chosen before anything is done, and a conversation is moved. */
import { expect, it, vi } from 'vitest';

import { KEYS } from '../keyHarness.js';
import { workerRoutes } from '../workerRoutes.js';
import { interactive, output, screen, temporaryState } from './interactiveClient.js';

temporaryState();

const laptop = (over: object = {}) => ({ id: 'laptop', name: 'Laptop', enabled: true, on: false, kinds: ['settings', 'commands'], waiting: 0, last: null, ...over });
const row = (over: object) => ({ here: '', there: '', on_here: true, on_there: true, secrets: [], ...over });

it('shows what differs, takes the choices and makes both the same', async () => {
  const worker = workerRoutes({
    'GET /api/own-computers': { computers: [laptop(), laptop({ id: 'mini', name: 'Mini' })], runs: [], moves: [] },
    'POST /api/own-computers/machines/laptop/compare': {
      same: 4, notices: ['keys_off'], rows: [
        row({ id: 'commands/both.md', kind: 'commands', label: 'both.md', action: 'choose', here: 'mine', there: 'yours' }),
        row({ id: 'commands/plan.md', kind: 'commands', label: 'plan.md', action: 'send', on_there: false }),
        row({ id: 'commands/key.md', kind: 'commands', label: 'key.md', action: 'stay', reason: 'key_inside', reason_text: 'holds a key' }),
      ],
    },
    'POST /api/own-computers/machines/laptop/sync': { sent: 1, fetched: 1, waiting: [], refused: [] },
  });
  const { view, sendText } = interactive(null);
  try {
    await sendText('/computers');
    await view.settle();
    expect(screen(view)).toMatch(/Laptop\s+not shared.*Mini\s+not shared/s);
    await view.type(KEYS.enter);
    expect(screen(view)).not.toContain('Turn off');
    await view.type(KEYS.enter);
    await view.settle();
    expect(worker.of('POST /api/own-computers/machines/laptop/compare')).toHaveLength(1);
    expect(screen(view)).toMatch(/keys not allowed on Laptop.*Turn it on\s+2 differ, 4 are the same.*different on both: choose.*goes to Laptop.*stays: holds a key/s);
    for (const key of [KEYS.down, KEYS.down, KEYS.enter]) await view.type(key);
    expect(screen(view)).toMatch(/This computer's\s+mine.*Laptop's\s+yours/s);
    for (const key of [KEYS.down, KEYS.enter]) await view.type(key);
    await view.type(KEYS.enter);
    await vi.waitFor(() => expect(output(view)).toContain('Laptop: 1 sent, 1 received'));
    expect(worker.of('POST /api/own-computers/machines/laptop/sync')[0]!.body).toEqual({
      kinds: ['settings', 'commands'], on: true, choices: { 'commands/both.md': 'there' },
    });
  } finally { view.unmount(); }
});

it('moves the conversation to the one computer there is, and says how far it is', async () => {
  let moves: object[] = [];
  const worker = workerRoutes({
    'GET /api/own-computers': () => ({ computers: [laptop()], runs: [], moves }),
    'POST /api/own-computers/moves/plan': {
      title: 'Trip', refused: null, notes: [{ code: 'ignored', text: 'Files that Git ignores stay: .env', text_zh: '…' }],
      choices: [{ how: 'forward', path: '/work/trip', name: 'trip' }, { how: 'none' }],
    },
    'POST /api/own-computers/moves': () => {
      moves = [{ id: 'm1', session_id: 's1', name: 'Laptop', title: 'Trip', way: 'there', state: 'failed', stage: 'sending', done: 1, total: 2, message: 'Laptop cannot be reached.' }];
      return moves[0]!;
    },
    'POST /api/own-computers/moves/m1/again': () => {
      moves = [{ ...moves[0]!, state: 'running' }];
      return moves[0]!;
    },
  });
  const { view, sendText } = interactive('s1');
  try {
    await sendText('/continue-on');
    await view.settle();
    await view.settle();
    expect(screen(view)).toMatch(/Into the project trip\s+\/work\/trip.*Only the conversation.*What stays/s);
    await view.type(KEYS.enter);
    await vi.waitFor(() => expect(output(view)).toContain('Moving to Laptop'));
    expect(worker.of('POST /api/own-computers/moves')[0]!.body).toMatchObject({ session_id: 's1', machine_id: 'laptop', way: 'there', choice: { how: 'forward' } });
    await sendText('/continue-on');
    await view.settle();
    expect(screen(view)).toMatch(/Laptop: Laptop cannot be reached.*Try again.*Cancel the move/s);
    for (const key of [KEYS.down, KEYS.enter]) await view.type(key);
    await view.settle();
    expect(screen(view)).toContain('transferring 50%');
  } finally { view.unmount(); }
});

it('says when a move left the conversation on both computers', async () => {
  const done = { id: 'm1', session_id: 's1', machine_id: 'laptop', name: 'Laptop', title: 'Trip', way: 'there', state: 'done', stage: 'done', done: 2, total: 2, new_session_id: 's2', archived: false, files_changed: true };
  let moves = [done, { ...done, id: 'm0', used_again: true }];
  workerRoutes({
    'GET /api/own-computers': () => ({ computers: [laptop()], runs: [], moves }),
    'POST /api/own-computers/moves/plan': { title: 'Trip', refused: null, notes: [], choices: [{ how: 'none' }] },
  });
  const { view, sendText } = interactive('s1');
  try {
    await sendText('/continue-on');
    await view.settle();
    expect(screen(view)).toMatch(/files changed meanwhile and did not go along.*Move it once more/s);
    expect(screen(view)).not.toContain('Bring it back');
    await view.type(KEYS.escape);
    moves = [{ ...done, id: 'm0', used_again: true }];
    await sendText('/continue-on');
    await view.settle();
    await view.settle();
    expect(screen(view)).toContain('Only the conversation');
  } finally { view.unmount(); }
});

it('brings a conversation back, with the files that were chosen', async () => {
  const done = { id: 'm1', session_id: 's1', machine_id: 'laptop', name: 'Laptop', title: 'Trip', way: 'there', state: 'done', stage: 'done', done: 2, total: 2, new_session_id: 's2', archived: true };
  const worker = workerRoutes({
    'GET /api/own-computers': { computers: [laptop()], runs: [], moves: [done] },
    'POST /api/own-computers/moves/plan': {
      title: 'Trip', refused: null, notes: [], choices: [{ how: 'forward', path: '/work/trip', name: 'trip' }, { how: 'none' }],
      ignored_files: [{ path: '.env', size: 3 }, { path: 'local.env', size: 3 }],
    },
    'POST /api/own-computers/moves': { ...done, id: 'm2', way: 'here' },
  });
  const { view, sendText } = interactive('s1');
  try {
    await sendText('/continue-on');
    await view.settle();
    expect(screen(view)).toMatch(/Laptop: done.*Bring it back.*Use the copy here after all/s);
    for (const key of [KEYS.down, KEYS.enter]) await view.type(key);
    await view.settle();
    expect(worker.of('POST /api/own-computers/moves/plan')[0]!.body).toEqual({ session_id: 's2', machine_id: 'laptop', way: 'here' });
    expect(screen(view)).toMatch(/Continue here: the copy on Laptop is archived.*Take along files Git ignores…\s+2 can go along/s);
    for (const key of [KEYS.down, KEYS.down, KEYS.enter]) await view.type(key);
    await view.type(KEYS.enter);
    expect(screen(view)).toMatch(/\.env\s+goes along.*local\.env\s+stays/s);
    await view.type(KEYS.escape);
    await view.settle();
    await view.type(KEYS.enter);
    await vi.waitFor(() => expect(output(view)).toContain('It is coming from Laptop'));
    expect(worker.of('POST /api/own-computers/moves')[0]!.body).toMatchObject({ session_id: 's2', way: 'here', choice: { how: 'forward', ignored: ['.env'] } });
  } finally { view.unmount(); }
});

it('says where a computer is paired when there is none', async () => {
  workerRoutes({ 'GET /api/own-computers': { computers: [], runs: [], moves: [] } });
  const { view, sendText } = interactive('s1');
  try {
    await sendText('/continue-on');
    await view.settle();
    expect(screen(view)).toContain('No other computer of yours is paired');
  } finally { view.unmount(); }
});

it('points to the question while nobody has said whose a computer is', async () => {
  workerRoutes({ 'GET /api/own-computers': { computers: [], not_asked: [{ id: 'laptop', name: 'Laptop' }], runs: [], moves: [] } });
  const { view, sendText } = interactive('s1');
  try {
    await sendText('/continue-on');
    await view.settle();
    expect(screen(view)).toContain('Is this yours: Laptop?');
  } finally { view.unmount(); }
});
