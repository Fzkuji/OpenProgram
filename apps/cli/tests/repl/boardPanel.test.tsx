/** /board: the tasks by what they need, the actions of one, and the typed forms. */
import { expect, it, vi } from 'vitest';

import { boardItems, taskActions, type Board, type BoardTask } from '../../src/screens/repl/panels/BoardPanel.js';
import { KEYS } from '../keyHarness.js';
import { workerRoutes } from '../workerRoutes.js';
import { interactive, output, screen, temporaryState } from './interactiveClient.js';

temporaryState();

const task = (id: string, title: string, over: Partial<BoardTask> = {}): BoardTask => ({
  id, title, description: '', state: 'ready', group: 'todo', agent: '', agent_name: null, waiting_for: [], parent_id: null, parts: null,
  session_id: null, problem_text: '', changes: null, result: '', cost_usd: 0, ...over,
});
const page = (items: BoardTask[], over: Partial<Board> = {}): Board => ({
  project: { id: 'p1', name: 'shop', worktrees: true }, items, running: 0, spent_usd: 0.5, held: null,
  limits: { max_parallel: 3, budget_usd: 5, auto_start: false, agent_accepts: false }, coordinator: null, ...over,
});
const review = task('wi_abcdef123456', 'Cart total', {
  state: 'review', group: 'attention', session_id: 's9', result: 'Adds up.', changes: { files: 2, branch: 'op/wt/cart', worktree_status: 'active' },
});

it('groups the tasks and offers what fits the state of each', () => {
  const items = boardItems(page([review, task('wi_2', 'Checkout', { state: 'waiting', waiting_for: [review.id] })]));
  expect(items.filter((row) => row.section).map((row) => [row.section, row.label, row.description])).toEqual([
    ['Needs you', 'abcdef  Cart total', 'to review'],
    ['To do', '2  Checkout', 'waits for Cart total'],
  ]);
  expect(taskActions(review).map((row) => row.label)).toEqual([
    'Accept', 'Accept without merging', 'Send back', 'Open its conversation', 'Show its text', 'Remove from the board']);
  expect(taskActions(task('x', 'x', { state: 'interrupted' })).map((row) => row.value)).toEqual(['continue', 'start', 'complete', 'remove']);
  expect(taskActions(task('x', 'x', { state: 'removed', group: 'removed' })).map((row) => row.value)).toEqual(['restore']);
  expect(taskActions(task('x', 'x', { state: 'working' })).map((row) => row.value)).toEqual(['stop']);
});

const projects = (emit: (frame: object) => void, messages: (action: string) => Array<Record<string, unknown>>) => async () => {
  await vi.waitFor(() => expect(messages('list_projects').length).toBeGreaterThan(0));
  const asked = messages('list_projects').at(-1)!;
  emit({ type: 'projects_list', data: { request_id: asked.request_id, projects: [{ id: 'p1', path: process.cwd() }], current_project_id: 'p1' } });
};

it('accepts a finished task, and says what a conflict leaves', async () => {
  let refused = true;
  const worker = workerRoutes({
    'GET /api/projects/p1/board': () => page([refused ? review : { ...review, state: 'done', group: 'done' }]),
    'POST /api/projects/p1/board/accept': () => {
      if (refused) { refused = false; return { status: 409, error: 'a.txt changed on both sides', code: 'merge_conflict' }; }
      return { item_id: review.id, session_id: null };
    },
  });
  const { view, sendText, emit, messages } = interactive(null);
  const answer = projects(emit, messages);
  try {
    await sendText('/board');
    await answer();
    await vi.waitFor(() => expect(screen(view)).toContain('Cart total'), 4000);
    expect(screen(view)).toMatch(/Board of shop · 0 of 3 running · \$0\.50 of \$5\.00/);
    for (const key of [KEYS.down, KEYS.down, KEYS.down, KEYS.enter]) await view.type(key);
    expect(screen(view)).toContain('merges 2 changed files');
    await view.type(KEYS.enter);
    await vi.waitFor(() => expect(output(view)).toContain('Not merged, nothing was changed'), 4000);
    expect(worker.of('POST /api/projects/p1/board/accept')[0]!.body).toEqual({ item_id: review.id });
  } finally { view.unmount(); }
});

it('adds and sends back with what is typed', async () => {
  const worker = workerRoutes({
    'GET /api/projects/p1/board': page([review]),
    'POST /api/projects/p1/board/add': { item_id: 'wi_999999aaaa', session_id: null },
    'POST /api/projects/p1/board/send_back': { item_id: review.id, session_id: 's9' },
  });
  const { view, sendText, emit, messages } = interactive(null);
  const answer = projects(emit, messages);
  try {
    await sendText('/board add Write the tests');
    await answer();
    await vi.waitFor(() => expect(worker.of('POST /api/projects/p1/board/add')[0]?.body).toEqual({ title: 'Write the tests' }), 4000);
    await vi.waitFor(() => expect(output(view)).toContain('(999999)'), 4000);
    await view.type(KEYS.escape);
    await sendText('/board back abcdef Round the total');
    await vi.waitFor(() => expect(messages('list_projects').length).toBe(2));
    await answer();
    await vi.waitFor(() => expect(worker.of('POST /api/projects/p1/board/send_back')[0]?.body).toEqual({ item_id: review.id, note: 'Round the total' }), 4000);
    await sendText('/board nonsense');
    expect(output(view)).toContain('Usage: /board');
  } finally { view.unmount(); }
});

it('changes the limits and restores a removed task', async () => {
  const removed = task('wi_777777aaaa', 'Old idea\u001b[2J', { state: 'removed', group: 'removed' });
  const worker = workerRoutes({
    'GET /api/projects/p1/board': page([removed]),
    'POST /api/projects/p1/board/settings': { item_id: null, session_id: null },
    'POST /api/projects/p1/board/restore': { item_id: removed.id, session_id: null },
  });
  const { view, sendText, emit, messages } = interactive(null);
  const answer = projects(emit, messages);
  try {
    await sendText('/board limit 2.5');
    await answer();
    await vi.waitFor(() => expect(worker.of('POST /api/projects/p1/board/settings')[0]?.body).toEqual({ budget_usd: 2.5 }), 4000);
    await vi.waitFor(() => expect(screen(view)).toContain('Removed tasks (1)'), 4000);
    expect(screen(view)).toContain('Limits');
    for (const key of [KEYS.down, KEYS.down, KEYS.enter]) await view.type(key);
    expect(screen(view)).toContain('Limits of this board');
    for (const key of [KEYS.down, KEYS.down, KEYS.enter]) await view.type(key);
    await vi.waitFor(() => expect(worker.of('POST /api/projects/p1/board/settings')[1]?.body).toEqual({ auto_start: true }), 4000);
    await vi.waitFor(() => expect(screen(view)).toContain('Limits of this board'), 4000);
    await view.type(KEYS.escape);
    for (const key of [KEYS.down, KEYS.down, KEYS.down, KEYS.enter]) await view.type(key);
    expect(screen(view)).toContain('Old idea');
    await view.type(KEYS.enter);
    await view.type(KEYS.enter);
    await vi.waitFor(() => expect(worker.of('POST /api/projects/p1/board/restore')[0]?.body).toEqual({ item_id: removed.id }), 4000);
  } finally { view.unmount(); }
});
