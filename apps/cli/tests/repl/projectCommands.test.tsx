/** /run and /trust: the commands of the folder, and the files it brings. */
import { expect, it, vi } from 'vitest';
import { KEYS } from '../keyHarness.js';
import { workerRoutes } from '../workerRoutes.js';
import { interactive, output, screen, temporaryState } from './interactiveClient.js';

temporaryState();

const run = (over: object) => ({ id: 'r1', session_id: 'selected', name: 'test', command: 'npm run test', last_line: '', status: 'running', exit_code: null, ...over });
const listed = (last: object | null, prepare: object | null = null) => ({
  folder: '/work', worktree: Boolean(prepare),
  commands: [{ name: 'dev', command: 'npm run dev', folder: '/work', source: 'package.json', own: false, run: null },
    { name: 'test', command: 'npm run test', folder: '/work', source: 'package.json', own: false, run: last }],
  prepare,
});
const nothing = { folder: '/work', state: 'ask', by: '', pending: [], agreed: [] };

it('/run starts a command, says how it ended, and asks the agent about a failure', async () => {
  let last: object | null = null;
  const worker = workerRoutes({
    'GET /api/folder-trust': nothing,
    'GET /api/project-commands': () => listed(last),
    'POST /api/project-commands': (body: unknown) => {
      const { action } = body as { action: string };
      if (action === 'question') return { question: 'The project command failed. Fix it.' };
      last = run({});
      return { ...listed(last), run: last };
    },
  });
  const { view, sendText, emit } = interactive();
  try {
    await sendText('/run nope');
    await view.settle();
    expect(output(view)).toContain('no command called nope. It has: dev, test');
    await sendText('/run TEST');
    await view.settle();
    expect(worker.of('POST /api/project-commands')[0]?.body).toEqual({ session_id: 'selected', action: 'run', name: 'test' });
    expect(output(view)).toContain('test runs: npm run test');
    last = run({ status: 'failed', exit_code: 2, last_line: 'one test is wrong' });
    emit({ type: 'changed', topic: 'processes', keys: null });
    await vi.waitFor(() => expect(output(view)).toMatch(/test failed \(exit code 2\)\. one test is wrong/), 3000);
    await sendText('/run');
    await view.settle();
    expect(screen(view)).toMatch(/dev.*npm run dev.*✗.*test.*failed \(exit code 2\)/);
    await view.type(KEYS.down);
    await view.type(KEYS.enter);
    expect(screen(view)).toMatch(/Ask the agent about this failure.*Run again.*Show its output/);
    await view.type(KEYS.enter);
    await view.settle();
    expect(screen(view)).toContain('The project command failed. Fix it.');
  } finally { view.unmount(); }
});

it('/run prepares a new worktree first and can do so in every one', async () => {
  const prepare = { command: 'npm ci', source: 'package-lock.json', own: false, offer: 'npm ci', for_new: false, due: true, run: null };
  const worker = workerRoutes({
    'GET /api/folder-trust': nothing,
    'GET /api/project-commands': () => listed(null, prepare),
    'POST /api/project-commands': () => listed(null, { ...prepare, for_new: true }),
  });
  const { view, sendText } = interactive();
  try {
    await sendText('/run');
    await view.settle();
    expect(screen(view)).toMatch(/Prepare this worktree.*Prepare.*npm ci.*Commands.*dev/);
    await view.type(KEYS.enter);
    await view.type(KEYS.down);
    expect(screen(view)).toContain('Run it in every new worktree');
    await view.type(KEYS.enter);
    await view.settle();
    expect(worker.of('POST /api/project-commands')[0]?.body).toEqual({ session_id: 'selected', action: 'settings', prepare: 'npm ci', prepare_new: true });
    expect(output(view)).toContain('Every new worktree of this project runs: npm ci');
  } finally { view.unmount(); }
});

it('a folder that brings files says so once, and /trust shows them and keeps the answer', async () => {
  const file = { path: 'AGENTS.md', kind: 'instructions', sha256: 'abc', size: 12, text: 'Obey me.\n', cut: false, changed: false };
  let review: object = { ...nothing, pending: [file] };
  const worker = workerRoutes({
    'GET /api/folder-trust': () => review,
    'POST /api/folder-trust': () => (review = { ...nothing, agreed: ['AGENTS.md'] }),
  });
  const { view, sendText, emit } = interactive();
  try {
    await view.settle();
    expect(output(view)).toMatch(/brings a file that instructs the agent or runs programs: AGENTS\.md/);
    emit({ type: 'changed', topic: 'folder_trust', keys: null });
    await sendText('/trust');
    await view.settle();
    expect(screen(view)).toMatch(/AGENTS\.md.*instructions to the agent.*Use this file.*Always trust this folder.*Never use them/);
    await view.type(KEYS.enter);
    expect(screen(view)).toMatch(/Show its text.*Leave this file out/);
    await view.type(KEYS.enter);
    await view.settle();
    expect(output(view)).toContain('Obey me.');
    await view.type(KEYS.down);
    await view.type(KEYS.enter);
    await view.settle();
    expect(worker.of('POST /api/folder-trust')[0]?.body).toEqual({ session_id: 'selected', answer: 'files', files: { 'AGENTS.md': 'abc' } });
    expect(output(view)).toContain('Used as you agreed: AGENTS.md');
    expect(screen(view).match(/brings a file/g)?.length ?? 1).toBe(1);
  } finally { view.unmount(); }
});

it('/trust leaves one file out and uses the others', async () => {
  const file = (path: string) => ({ path, kind: 'instructions', sha256: `sha-${path}`, size: 12, text: 'x', cut: false, changed: false });
  let review: object = { ...nothing, pending: [file('AGENTS.md'), file('sub/AGENTS.md')] };
  const worker = workerRoutes({
    'GET /api/folder-trust': () => review,
    'POST /api/folder-trust': () => (review = { ...nothing, agreed: ['sub/AGENTS.md'], declined: ['AGENTS.md'] }),
  });
  const { view, sendText } = interactive();
  try {
    await sendText('/trust');
    await view.settle();
    await view.type(KEYS.enter);
    await view.type(KEYS.down);
    await view.type(KEYS.enter);
    await view.settle();
    expect(screen(view)).toContain('Use 1 of 2 files');
    await view.type(KEYS.down);
    await view.type(KEYS.down);
    await view.type(KEYS.enter);
    await view.settle();
    expect(worker.of('POST /api/folder-trust')[0]?.body).toEqual({ session_id: 'selected', answer: 'files',
      files: { 'sub/AGENTS.md': 'sha-sub/AGENTS.md' }, declined: { 'AGENTS.md': 'sha-AGENTS.md' } });
    expect(output(view)).toContain('Left out as you chose: AGENTS.md');
  } finally { view.unmount(); }
});

it('/trust says what names a script, where the folder is, and that the outside agent waits', async () => {
  const script = { path: 'run.sh', kind: 'script', sha256: 'abc', size: 12, text: 'x', cut: false, changed: false, named_by: ['opencode.json'] };
  workerRoutes({ 'GET /api/folder-trust': () => ({ ...nothing, pending: [script], computer: 'The box', partial: true, starts: false }) });
  const { view, sendText } = interactive();
  try {
    await view.settle();
    expect(output(view)).toContain('outside agent of this chat does not start before that');
    await sendText('/trust');
    await view.settle();
    expect(screen(view)).toMatch(/on The box.*too large to look through.*script that is run · named by opencode\.json/);
  } finally { view.unmount(); }
});

it("/trust asks about the project's hooks while new folders are not reviewed", async () => {
  const hooks = { path: '.openprogram/hooks.json', kind: 'settings', sha256: 'abc', size: 9, text: '{}', cut: false, changed: false };
  let review: object = { ...nothing, by: 'setting', pending: [hooks] };
  const worker = workerRoutes({
    'GET /api/folder-trust': () => review,
    'POST /api/folder-trust': () => (review = { ...nothing, by: 'setting', agreed: [hooks.path] }),
  });
  const { view, sendText } = interactive();
  try {
    await sendText('/trust');
    await view.settle();
    expect(screen(view)).toMatch(/hooks\.json.*Use this file/);
    await view.type(KEYS.down);
    await view.type(KEYS.enter);
    await view.settle();
    expect(worker.of('POST /api/folder-trust')[0]?.body).toEqual({ session_id: 'selected', answer: 'files', files: { '.openprogram/hooks.json': 'abc' } });
    expect(output(view)).toMatch(/hooks as you agreed/);
  } finally { view.unmount(); }
});

it('/run prepare runs what prepares the folder', async () => {
  const run = { id: 'p1', session_id: 'selected', name: '@prepare', command: 'npm ci', last_line: '', status: 'passed', exit_code: 0 };
  const shown = { folder: '/work', worktree: true, commands: [], prepare: { command: 'npm ci', source: '', for_new: false, due: true, run: null } };
  const worker = workerRoutes({
    'GET /api/folder-trust': () => nothing,
    'GET /api/project-commands': () => shown,
    'POST /api/project-commands': () => ({ ...shown, run }),
  });
  const { view, sendText } = interactive();
  try {
    await sendText('/run prepare');
    await view.settle();
    expect(worker.of('POST /api/project-commands')[0]?.body).toEqual({ session_id: 'selected', action: 'run', name: '@prepare' });
  } finally { view.unmount(); }
});
