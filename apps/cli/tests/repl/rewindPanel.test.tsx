/** /rewind: what it says about the files and the snapshots before anything changes, and what it asks the Worker for. */
import { expect, it, vi } from 'vitest';
import { KEYS } from '../keyHarness.js';
import { planLines, pointDescription, rewoundText } from '../../src/screens/repl/panels/RewindPanel.js';
import { workerRoutes } from '../workerRoutes.js';
import { interactive, output, screen, temporaryState } from './interactiveClient.js';

/** The conversation as the Worker answers the read after a rewind. */
const readAgain = (emit: (frame: object) => void) => emit({ type: 'session_loaded', data: {
  id: 'selected', active_branch_id: null, run_active: false, run_seq: 0, messages: [{ id: 'u0', role: 'user', content: 'An earlier message' }],
} });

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
    'POST /api/chat/rewind': () => {
      // The head moved: the conversation is read while the rewind still holds it.
      emit({ type: 'transcript_update', data: {
        session_id: 'selected', view: 'selected', previous: 1, revision: 2, stamp: 'record:2', changes: [{ kind: 'window_stale', head_id: 'u0', reason: 'branch' }],
      } });
      emit({ type: 'session_loaded', data: {
        id: 'selected', active_branch_id: null, messages: [], run_active: true, run_seq: 0, run_task: { op_id: 'op', op_kind: 'rewind', msg_id: 'op' },
      } });
      return { status: 'committed', user_text: 'Tidy the scripts', restored_paths: ['/p/x', '/p/gone.txt'], skipped: [], errors: ['b.py is in use'] };
    },
  });
  const { view, sendText, messages, emit } = interactive();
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
    expect(messages('load_session').length).toBe(reads + 2);
    await vi.waitFor(() => expect(screen(view)).toContain('Tidy the scripts'));
    // What it did is still said once the conversation was read again, by the read that the end of the operation asks for.
    emit({ type: 'running_task_clear', data: { session_id: 'selected', msg_id: 'op', run_seq: 0 } });
    expect(messages('load_session').length).toBe(reads + 3);
    readAgain(emit);
    await view.settle();
    const after = screen(view);
    expect(after).toMatch(/An earlier message.*2 files were put back\..*Some files were not restored: b\.py is in use.*\/rewind can undo this/);
    expect(after.match(/2 files were put back/g)).toHaveLength(1);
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

/** Rewinds to the only message, whose stored text is `text`, with the image files the Worker has. */
async function rewound(text: string, images: Record<string, Buffer>) {
  const worker = workerRoutes({
    'POST /api/chat/rewind_points': { points: [{ msg_id: 'u1', user_text: text }] },
    'POST /api/chat/rewind_marks': { marks: [] },
    'POST /api/chat/rewind_plan': { ...plan, has_changes: false, observed: [], no_snapshots: [], beside: [] },
    'POST /api/chat/rewind': { status: 'committed', user_text: text },
    'GET /api/file-raw': (_body, url) => {
      const bytes = images[url.searchParams.get('path')!];
      return bytes ? new Response(bytes) : { status: 404 };
    },
  });
  const shown = interactive();
  await shown.sendText('/rewind');
  await shown.view.settle();
  await shown.view.type(KEYS.enter);
  await shown.view.settle();
  await shown.view.type(KEYS.enter);
  await vi.waitFor(() => expect(output(shown.view)).toContain('Rewound.'));
  await shown.view.settle();
  readAgain(shown.emit);
  await shown.view.settle();
  return { ...shown, worker };
}

it('puts the images of the message back as images, and says which could not be read', async () => {
  const pasted = '[attachment: image-1.png (png, 1 KB, 10x10) @json "C:/chat/files/a.png"]';
  const lost = '[attachment: gone.png (png, 1 KB) @json "C:/chat/files/gone.png"]';
  const report = '[attachment: report.pdf (pdf, 3 KB) @json "C:/work/report.pdf"]';
  const { view, chats, worker } = await rewound(`What is on ${pasted} and ${lost}, see ${report}?`, { 'C:/chat/files/a.png': Buffer.from('picture') });
  try {
    expect(worker.of('GET /api/file-raw')[0]?.query).toEqual({ path: 'C:/chat/files/a.png', session_id: 'selected' });
    // The input is one line that shows its end.
    expect(screen(view)).toMatch(/#1\] and \[attachment: gone\.png .*\], see \[PDF #2\]\?/);
    expect(screen(view)).toContain('Not attached again, its place is in the text: gone.png');
    await view.type(KEYS.enter);
    await view.settle();
    expect(chats()[0]).toMatchObject({
      text: `What is on [attachment: image-1.png (png, 1 KB)] and ${lost}, see ${report}?`,
      attachments: [{ type: 'image', filename: 'image-1.png', media_type: 'image/png', data: Buffer.from('picture').toString('base64') }],
    });
  } finally { view.unmount(); }
});

it('undoes the last rewind', async () => {
  const worker = workerRoutes({
    'POST /api/chat/rewind_points': { points: [] },
    'POST /api/chat/rewind_marks': { marks: [{ edge_id: 'e', variant: 'pending', available: true }] },
    'POST /api/chat/rewind_undo': { status: 'committed', marks: [] },
  });
  const { view, sendText, emit } = interactive();
  try {
    await sendText('/rewind');
    await view.settle();
    expect(screen(view)).toMatch(/Undo the last rewind.*files stay/);
    await view.type(KEYS.enter);
    await view.settle();
    expect(worker.of('POST /api/chat/rewind_undo')[0]?.body).toEqual({ session_id: 'selected', edge_id: 'e' });
    expect(output(view)).toContain('The rewind was undone');
    readAgain(emit);
    await view.settle();
    expect(screen(view)).toMatch(/An earlier message.*The rewind was undone/);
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

it('displays file count, +N -M diff stats, and timestamp on checkpoint rows and supports code-only mode', async () => {
  const nowSec = Math.floor(Date.now() / 1000);
  expect(pointDescription({
    msg_id: 'u2',
    file_count: 2,
    additions: 14,
    deletions: 3,
    created_at: nowSec - 120,
    code_available: true,
  }, nowSec * 1000)).toBe('2 files · +14 −3 · 2 min ago');

  const worker = workerRoutes({
    'POST /api/chat/rewind_points': {
      points: [
        { msg_id: 'u2', user_text: 'Refactor parser', file_count: 2, additions: 14, deletions: 3, created_at: nowSec - 120, code_available: true },
        { msg_id: 'u1', user_text: 'Initial ask', file_count: 0, additions: 0, deletions: 0, created_at: nowSec - 600, code_available: false },
      ],
    },
    'POST /api/chat/rewind_marks': { marks: [] },
    'POST /api/chat/rewind_plan': { ...plan, observed: [], no_snapshots: [], beside: [] },
    'POST /api/chat/rewind': { status: 'committed', user_text: 'Refactor parser', restored_paths: ['/p/a.ts'] },
  });
  const { view, sendText } = interactive();
  try {
    await sendText('/rewind');
    await view.settle();
    const listScreen = screen(view);
    expect(listScreen).toContain('Refactor parser');
    expect(listScreen).toContain('2 files · +14 −3 · 2 min ago');
    expect(listScreen).toContain('10 min ago · conversation only');
    // Select u2, then navigate down to "Files only" (code mode)
    await view.type(KEYS.enter);
    await view.settle();
    await view.type(KEYS.down);
    await view.type(KEYS.down);
    await view.type(KEYS.enter);
    await view.settle();
    expect(worker.of('POST /api/chat/rewind')[0]?.body).toMatchObject({
      session_id: 'selected',
      msg_id: 'u2',
      mode: 'code',
      plan_hash: 'h3',
    });
    expect(output(view)).toContain('1 file was put back.');
  } finally { view.unmount(); }
});
