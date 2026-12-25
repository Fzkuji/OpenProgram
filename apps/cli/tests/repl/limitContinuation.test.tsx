/** The line about a reply a usage limit ended, and /continue. */
import { describe, expect, it, vi } from 'vitest';
import { limitText, type LimitContinuation } from '../../src/screens/repl/useLimitContinuation.js';
import { workerRoutes } from '../workerRoutes.js';
import { interactive, output, screen, temporaryState } from './interactiveClient.js';

temporaryState();

const PATH = '/api/sessions/selected/limit-continuation';
const view = (fields: Partial<LimitContinuation> = {}): LimitContinuation => ({
  reply_id: 'r1', state: 'waiting', resets_at: Date.now() / 1000 + 3600, continues_at: Date.now() / 1000 + 3660, count: 0, max_in_a_row: 5, ...fields,
});
const loaded = (reply: object) => ({ type: 'session_loaded', data: {
  id: 'selected', active_branch_id: 'main', run_active: false, run_seq: 1,
  turns: [{ id: 'u1', rows: [
    { id: 'u1', role: 'user', rowKind: 'user', content: 'go on', status: 'done' },
    { id: 'r1', role: 'assistant', rowKind: 'assistant', content: 'partly', blocks: [{ id: 't', type: 'text', text: 'partly' }], ...reply },
  ] }],
  window: { head_id: 'r1', revision: 1, stamp: 'record:1', before: null, after: null, start: 0, end: 1, total: 1 },
} });

describe('a reply ended by a usage limit', () => {
  it('shows when it goes on, and can be cancelled and continued', async () => {
    let now = view();
    const worker = workerRoutes({
      [`GET ${PATH}`]: () => ({ continuation: now }),
      [`POST ${PATH}`]: ({ action }: { action: string }) => {
        now = view({ state: action === 'cancel' ? 'cancelled' : 'waiting' });
        return { continuation: now };
      },
    });
    const { view: terminal, sendText, emit } = interactive('selected', { loaded: false });
    try {
      emit(loaded({ status: 'error', errorReason: 'rate_limit' }));
      await vi.waitFor(() => expect(worker.of(`GET ${PATH}`)).toHaveLength(1));
      await terminal.settle();
      expect(worker.of(`GET ${PATH}`)[0]?.query).toEqual({ reply_id: 'r1' });
      expect(screen(terminal)).toMatch(/Usage limit · continues automatically at \S+.*\/continue cancel/);
      await sendText('/continue cancel');
      expect(worker.of(`POST ${PATH}`)[0]?.body).toEqual({ reply_id: 'r1', action: 'cancel' });
      expect(screen(terminal)).toContain('automatic continuation cancelled');
      await sendText('/continue');
      expect(worker.of(`POST ${PATH}`)[1]?.body).toEqual({ reply_id: 'r1', action: 'continue' });
      expect(screen(terminal)).toContain('continues automatically at');
      // Cancelled in the browser: the frame brings it here.
      now = view({ state: 'cancelled' });
      emit({ type: 'limit_continuation', data: { session_id: 'selected', reply_id: 'r1' } });
      await terminal.settle();
      expect(screen(terminal)).toContain('automatic continuation cancelled');
    } finally { terminal.unmount(); }
  });

  it('stays with its conversation when the answer comes after another was opened', async () => {
    let answer!: () => void;
    const late = new Promise<void>((resolve) => { answer = resolve; });
    workerRoutes({ [`GET ${PATH}`]: { continuation: view({ state: 'cancelled' }) } });
    const quick = fetch;
    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
      if (init?.method !== 'POST') return quick(url, init);
      await late;
      return new Response(JSON.stringify({ continuation: view() }));
    });
    const { view: terminal, sendText, emit } = interactive('selected', { loaded: false });
    try {
      emit(loaded({ status: 'error', errorReason: 'rate_limit' }));
      await vi.waitFor(() => expect(screen(terminal)).toContain('automatic continuation cancelled'));
      await sendText('/continue');
      await sendText('/new');
      expect(screen(terminal)).not.toContain('Usage limit');
      answer();
      await terminal.settle();
      expect(screen(terminal)).not.toContain('Usage limit');
    } finally { terminal.unmount(); }
  });

  it('is not asked about for another end, and /continue says so', async () => {
    const worker = workerRoutes({});
    const { view: terminal, sendText, emit } = interactive('selected', { loaded: false });
    try {
      emit(loaded({ status: 'error', errorReason: 'network' }));
      await sendText('/continue');
      expect(worker.of(`GET ${PATH}`)).toHaveLength(0);
      expect(output(terminal)).toContain('No usage limit ended the last reply');
    } finally { terminal.unmount(); }
  });

  it.each([
    [{ state: 'waiting', count: 1 }, /continues automatically at .*\(2\/5\)/],
    [{ state: 'waiting', continues_at: 10 }, /continuing automatically/],
    [{ state: 'stopped' }, /stopped after 5 automatic continuations in a row · \/continue goes on at/],
    [{ state: 'expired', resets_at: 10 }, /while OpenProgram was not running · \/continue goes on now/],
    [{ state: 'off' }, /off in \/config/],
    [{ state: 'failed' }, /could not be continued/],
  ] as const)('%o', (fields, expected) => {
    expect(limitText(view(fields as Partial<LimitContinuation>), Date.now() / 1000)).toMatch(expected);
  });
});
