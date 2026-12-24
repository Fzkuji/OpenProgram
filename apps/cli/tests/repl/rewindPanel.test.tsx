/** /rewind: what it says about the files and the snapshots before anything changes, and what it asks the Worker for. */
import { expect, it, vi } from 'vitest';
import { KEYS } from '../keyHarness.js';
import { planLines, rewoundText } from '../../src/screens/repl/panels/RewindPanel.js';
import { workerRoutes } from '../workerRoutes.js';
import { interactive, output, screen, temporaryState } from './interactiveClient.js';

temporaryState();

const points = [
  { msg_id: 'u2', user_text: 'Tidy the scripts', code_available: true },
  { msg_id: 'u1', user_text: 'Hello', code_available: false },
];
const hashes = { conversation: 'h1', code_and_conversation: 'h2', code: 'h3' };
const plan = {
  status: 'ready', has_changes: true, summary: { files: 1, additions: 2, deletions: 0 }, skipped: [],
  observed: [
    { path: '/p/gone.txt', action: 'restore' },
    { path: '/p/src/a.txt', action: 'skip', reason: 'in_the_way', blocker: '/p/src', blocker_kind: 'link' },
  ],
  no_snapshots: ['too_large'], snapshot_limits: { files: 50_000, bytes: 2 * 1024 ** 3, scanned_bytes: 512 * 1024 },
  beside: [{ session_id: 's2', title: 'Tidy up' }], plan_hashes: hashes, idempotency_key: 'k',
};

it('says why there are no snapshots, who else worked there and what is in the way, then puts back what is chosen', async () => {
  const worker = workerRoutes({
    'POST /api/chat/rewind_points': { points },
    'POST /api/chat/rewind_marks': { marks: [] },
    'POST /api/chat/rewind_plan': ({ restore_observed }) => ({
      ...plan, observed: plan.observed.map((row) => ({ ...row, selected: restore_observed.includes(row.path) })),
    }),
    'POST /api/chat/rewind': { status: 'committed', user_text: 'Tidy the scripts', restored_paths: ['/p/x', '/p/gone.txt'], skipped: [] },
  });
  const { view, sendText, messages } = interactive();
  try {
    await sendText('/rewind');
    await view.settle();
    expect(screen(view)).toMatch(/Tidy the scripts.*Hello.*conversation only/);
    await view.type(KEYS.enter);
    await view.settle();
    const shown = screen(view);
    expect(shown).toContain('1 file · +2 −0');
    expect(shown).toMatch(/a\.txt: a link is now at \/p\/src\. Move or rename it, then rewind again/);
    expect(shown).toContain('more than 50,000 files or 2 GB');
    expect(shown).toMatch(/Another conversation worked in this folder at the same time: “Tidy up”/);
    // The file a command deleted is put back only when it is checked.
    for (let step = 0; step < 3; step += 1) await view.type(KEYS.down);
    expect(screen(view)).toContain('0 of 1 go back');
    await view.type(KEYS.enter);
    await view.type(' ');
    await view.type(KEYS.enter);
    await view.settle();
    expect(screen(view)).toContain('1 of 1 go back');
    const reads = messages('load_session').length;
    await view.type(KEYS.enter);
    await view.settle();
    expect(worker.of('POST /api/chat/rewind')[0]?.body).toEqual({
      session_id: 'selected', msg_id: 'u2', plan_hash: 'h2', idempotency_key: 'k', mode: 'code_and_conversation', restore_observed: ['/p/gone.txt'],
    });
    expect(output(view)).toContain('2 files were put back');
    expect(messages('load_session').length).toBe(reads + 1);
    await vi.waitFor(() => expect(screen(view)).toContain('Tidy the scripts'));
  } finally { view.unmount(); }
});

it('keeps the plan on screen when the Worker refuses, and says why', async () => {
  const worker = workerRoutes({
    'POST /api/chat/rewind_points': { points: points.slice(1) },
    'POST /api/chat/rewind_marks': { marks: [] },
    'POST /api/chat/rewind_plan': { ...plan, has_changes: false, observed: [], no_snapshots: [], beside: [] },
    'POST /api/chat/rewind': { status: 409, error: 'a branch runs', code: 'branch_running', blocking: { branch_name: 'fix' } },
  });
  const { view, sendText } = interactive();
  try {
    await sendText('/rewind');
    await view.settle();
    await view.type(KEYS.enter);
    await view.settle();
    await view.type(KEYS.enter);
    await view.settle();
    expect(screen(view)).toMatch(/Branch “fix” is running\..*Rewind the conversation/);
    // The next try applies a plan of its own.
    expect(worker.of('POST /api/chat/rewind_plan')).toHaveLength(2);
  } finally { view.unmount(); }
});

it('undoes the last rewind', async () => {
  const worker = workerRoutes({
    'POST /api/chat/rewind_points': { points: [] },
    'POST /api/chat/rewind_marks': { marks: [{ edge_id: 'e', variant: 'pending', available: true }] },
    'POST /api/chat/rewind_undo': { status: 'committed', marks: [] },
  });
  const { view, sendText } = interactive();
  try {
    await sendText('/rewind');
    await view.settle();
    expect(screen(view)).toMatch(/Undo the last rewind.*files stay/);
    await view.type(KEYS.enter);
    await view.settle();
    expect(worker.of('POST /api/chat/rewind_undo')[0]?.body).toEqual({ session_id: 'selected', edge_id: 'e' });
    expect(output(view)).toContain('The rewind was undone');
  } finally { view.unmount(); }
});

it('names each fact on a line of its own', () => {
  expect(planLines({ status: 'ready', no_snapshots: ['no_git'] })).toEqual([
    'Snapshots need Git, and none was found on this computer. Of what commands and other tools changed, only files up to 512 KB have a copy, 64 for each command.',
    'Only changes made by edit tools are put back by themselves. Commits stay.',
  ]);
  expect(planLines({ status: 'unavailable', code_unavailable_reason: 'evicted' })).toEqual([
    "Code can't be restored: the saved copies for this point were cleaned up.",
  ]);
  expect(rewoundText('conversation', {}, 'Hello')).toMatch(/^Rewound\. Files stay.*\n.*undo.*\nThe message was:\nHello$/);
});
