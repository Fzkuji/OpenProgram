/** The conversation opens with its newest page; older ones are read on the way up. */
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { expect, it, vi } from 'vitest';
import { interactive, output, screen, temporaryState } from './interactiveClient.js';

temporaryState();

const TOTAL = 60;
const turns = (from: number, to: number) => Array.from({ length: to - from }, (_, at) => ({
  id: `u${from + at}`,
  rows: [
    { id: `u${from + at}`, role: 'user', rowKind: 'user', status: 'done', content: `question ${from + at}.` },
    { id: `a${from + at}`, role: 'assistant', rowKind: 'assistant', status: 'done', content: `answer ${from + at}.` },
  ],
}));
const page = (from: number, to: number) => ({
  turns: turns(from, to),
  window: { head_id: 'h', revision: 1, before: from ? `u${from}` : null, after: null, start: from, end: to, total: TOTAL },
});
const PAGE_UP = '\x1b[5~';
const HOME = '\x1b[H';

const open = async (altScreen = true) => {
  const session = interactive('paged', { loaded: false, altScreen });
  const { emit, messages, view } = session;
  emit({ type: 'session_loaded', data: { id: 'paged', active_branch_id: 'a', run_active: false, run_seq: 1, ...page(30, TOTAL) } });
  await view.settle();
  const older = () => messages('load_session').filter((frame) => 'history_before' in frame);
  const answer = async (from: number) => {
    const { request_id, history_before } = older().at(-1)!;
    emit({ type: 'session_history_page', data: { id: 'paged', request_id, ...page(from, Number(String(history_before).slice(1))) } });
    await view.settle();
  };
  return { ...session, older, answer };
};

it('asks for no older page at the end, for one near the top, and keeps the rows in view', async () => {
  const { view, older, answer, messages } = await open();
  expect(messages('load_session')[0]).toMatchObject({ history_version: 3 });
  expect(screen(view)).toContain('answer 59.');
  expect(older()).toHaveLength(0);
  for (let presses = 0; presses < 12 && !older().length; presses += 1) await view.type(PAGE_UP);
  expect(older()).toMatchObject([{ session_id: 'paged', history_before: 'u30', history_version: 3 }]);
  await view.settle();
  const seen = screen(view).match(/answer \d+\./g)!;
  await answer(10);
  expect(screen(view).match(/answer \d+\./g)).toEqual(seen);
  expect(older()).toHaveLength(1);
  view.unmount();
});

it('goes to the first message on Home', async () => {
  const { view, older, answer } = await open();
  await view.type(HOME);
  for (const from of [15, 0]) {
    await vi.waitFor(() => expect(older().at(-1)?.history_before).toBe(from ? 'u30' : 'u15'));
    await answer(from);
  }
  expect(screen(view)).toContain('question 0.');
  expect(older()).toHaveLength(2);
  view.unmount();
});

it('writes an inline conversation once, when all of it is read', async () => {
  const { view, older, answer } = await open(false);
  for (const from of [20, 10, 0]) {
    expect(output(view)).not.toContain('answer');
    await answer(from);
  }
  expect(older()).toHaveLength(3);
  expect(output(view).match(/answer \d+\./g)).toEqual(turns(0, TOTAL).map((turn) => turn.rows[1]!.content));
  view.unmount();
});

it('shows what it has, and does not ask at every render, when an older page cannot be read', async () => {
  for (const altScreen of [true, false]) {
    const { view, older, emit, messages } = await open(altScreen);
    if (altScreen) await view.type(HOME);
    const { request_id } = older().at(-1)!;
    emit({ type: 'operation_error', data: { action: 'load_session', session_id: 'paged', request_id, code: 'cursor_not_on_branch', retryable: true } });
    await view.settle();
    await view.type('a');
    await view.type('b');
    expect(older()).toHaveLength(1);
    expect(messages('load_session').at(-1)).toMatchObject({ history_latest: true });
    expect(screen(view)).toContain(altScreen ? 'question 30.' : 'answer 59.');
    if (!altScreen) expect(output(view)).toContain('The older messages could not be read.');
    view.unmount();
  }
});

it('reads the newest page once when an answered message brought no rows', async () => {
  const { view, sendText, chats, emit, messages } = interactive(null);
  await sendText('hello');
  const { session_id, client_request_id } = chats()[0]!;
  // A frame without the type of the acknowledgement would be filled in by the test's Worker.
  emit({ type: 'transcript_gap', data: { session_id } });
  expect(client_request_id).toBeTruthy();
  expect(messages('load_session')).toMatchObject([{ session_id, history_latest: true, history_version: 3 }]);
  view.unmount();
});

it('exports the whole conversation', async () => {
  const folder = mkdtempSync(join(tmpdir(), 'cli-export-'));
  try {
    const { view, older, answer, sendText } = await open();
    const file = join(folder, 'all.md');
    await sendText(`/export ${file}`);
    await answer(20);
    await vi.waitFor(() => expect(older()).toHaveLength(2));
    await answer(0);
    await vi.waitFor(() => expect(readFileSync(file, 'utf8')).toContain('answer 59.'));
    const written = readFileSync(file, 'utf8').match(/answer \d+\./g);
    expect(written).toEqual(turns(0, TOTAL).map((turn) => turn.rows[1]!.content));
    view.unmount();
  } finally { rmSync(folder, { recursive: true, force: true }); }
});
