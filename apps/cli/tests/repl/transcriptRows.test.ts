/** The terminal's transcript, fed what the Worker sends. */
import { readFileSync, readdirSync } from 'node:fs';
import { join } from 'node:path';
import { describe, expect, it, vi } from 'vitest';
import { TranscriptRows } from '../../src/screens/repl/transcriptRows.js';
import { handleChatResponse, showText } from '../../src/screens/repl/wsHandlers/handleChatResponse.js';
import { setLanguage } from '../../src/i18n.js';

type Frame = Record<string, any>;

const recordings = join(import.meta.dirname, '../../../web/tests/chat/transcript/recordings');
const loaded = (frames: Frame[]) => frames.find((frame) => frame.type === 'session_loaded')!.data;

describe('recordings of the Worker', () => {
  for (const file of readdirSync(recordings)) {
    const recording = JSON.parse(readFileSync(join(recordings, file), 'utf8'));
    it(`${recording.name}: what was watched says the same as a read of it`, () => {
      const live = new TranscriptRows(vi.fn());
      const gaps: string[] = [];
      for (const step of recording.timeline as Frame[]) {
        const { frame, read, compose, reopen, page } = step;
        if (read) live.load(loaded(read.frames), true, true);
        else if (reopen) live.reset();
        // The terminal reads older pages only.
        else if (page?.direction === 'older') live.prepend(page.frames.find((entry: Frame) => entry.type === 'session_history_page').data);
        else if (compose) live.sent('local', compose.client_request_id, compose.text);
        if (!frame) continue;
        if (frame.type === 'transcript_update' && frame.data.view === frame.data.session_id && live.update(frame.data).read) gaps.push('update');
        if (frame.type === 'chat_ack' && frame.data.first_read) live.merge(frame.data.first_read);
        if (frame.type === 'chat_response' && frame.data.type === 'stream_event' && !showText(frame.data, live)) gaps.push('text');
      }
      const cold = new TranscriptRows(vi.fn());
      cold.load(loaded(recording.cold), false);
      const text = ({ drawn }: TranscriptRows) =>
        [...drawn.committed, ...(drawn.streaming ? [drawn.streaming] : [])].map((turn) => [turn.id, turn.role, turn.text]);
      expect(text(live).length).toBeGreaterThan(0);
      expect(text(live)).toEqual(text(cold).slice(live.before ? -text(live).length : 0));
      expect(gaps).toEqual([]);
    });
  }
});

const user = (id: string, extra: Frame = {}) => ({ id, role: 'user', rowKind: 'user', status: 'done', content: `question ${id}`, ...extra });
const answer = (id: string, status = 'done', blocks: Frame[] = [{ type: 'text', text: `answer ${id}` }]) => ({
  id, role: 'assistant', rowKind: 'assistant', status, blocks,
  content: blocks.flatMap((block) => (block.type === 'text' ? [block.text] : [])).join('\n\n'),
});
const turns = (from: number, to: number): any[] =>
  Array.from({ length: to - from }, (_, at) => ({ id: `u${from + at}`, rows: [user(`u${from + at}`), answer(`a${from + at}`)] }));
const window = (start: number, end: number, revision = 1) =>
  ({ head_id: null, revision, stamp: `record:${revision}`, before: start ? `u${start}` : null, after: null, start, end, total: end });
const held = (count: number, start = 0) => {
  const rows = new TranscriptRows(vi.fn());
  rows.load({ turns: turns(start, start + count), window: window(start, start + count) }, false);
  return rows;
};
const running = (rows: TranscriptRows, revision = 2, blocks: Frame[] = []) => rows.update({
  session_id: 's', view: 's', stamp: 'record:9', previous: revision - 1, revision, changes: [{
    kind: 'turn_upsert', afterTurnId: null, turn: { id: 'u', rows: [user('u'), answer('a', 'running', blocks)] as any },
  }],
});
const text = (rows: TranscriptRows, offset: number, delta: string) =>
  rows.frame({ type: 'text', rowId: 'a', itemId: 'text:0', itemIndex: 0, offset, text: delta });
const shown = (rows: TranscriptRows) => rows.drawn.committed.map((turn) => turn.text);

describe('TranscriptRows', () => {
  it('says where it stands, and takes an answer that names what it holds', () => {
    const rows = held(3);
    const call = { id: 'c', type: 'tool', tool: 'read', tool_call_id: 'c', input: '{}' };
    running(rows, 2, [call]);
    rows.frame({ type: 'text', rowId: 'a', itemId: 'text:0', itemIndex: 1, offset: 0, text: 'one' });
    expect(rows.position).toEqual({ stamp: 'record:9', first: 'u0', last: 'u', replies: {
      a: { blocks: 2, last: 'text:0', text: 3, content: 3, thinking: 0 },
    } });
    const done = { ...call, result: 'found' };
    const page = { window: window(2, 5, 7), turns: [
      { id: 'u2', rows: [{ id: 'u2', same: true }, { id: 'a2', same: true }] },
      { id: 'u', rows: [{ id: 'u', same: true }, {
        id: 'a', role: 'assistant', rowKind: 'assistant', status: 'running', content: ' two', blocks: [{ id: 'text:0', type: 'text', text: ' two' }],
        kept: { blocks: 1, tools: 0, text: 3, content: 3, changed: [{ index: 0, block: done }] },
      }] },
      ...turns(9, 10),
    ] as any };
    rows.load(rows.whole(page)!, true);
    expect(shown(rows)).toEqual(['question u0', 'answer a0', 'question u1', 'answer a1', 'question u2', 'answer a2', 'question u', 'one two', 'question u9', 'answer a9']);
    expect(rows.position).toMatchObject({ stamp: 'record:7', first: 'u0', last: 'u9' });
    expect(rows.whole({ turns: [{ id: 'x', rows: [{ id: 'x', same: true }] }] })).toBeUndefined();
    rows.clear();
    expect(rows.position).toBeUndefined();
  });

  for (const count of [10, 100, 400]) {
    it(`draws none of ${count} finished turns again for an update of the reply`, () => {
      const rows = held(count);
      running(rows);
      const before = rows.drawn.committed;
      expect(before).toHaveLength(count * 2 + 1);
      text(rows, 0, 'one');
      text(rows, 3, ' two');
      expect(rows.drawn.committed).toBe(before);
      expect(rows.streaming).toMatchObject({ id: 'a', text: 'one two', streaming: true });
    });
  }

  it('keeps older turns over a read only while each of their changes has reached it, or the read says so', () => {
    const read = (rows: TranscriptRows, joins?: true) => {
      rows.load({ turns: turns(24, 30), window: { ...window(24, 30, 3), ...(joins ? { joins } : {}) } }, false);
      return rows.position?.first;
    };
    expect(read(held(30))).toBe('u0');
    const away = held(30);
    away.loseTouch();
    expect(read(away, true)).toBe('u0');
    expect(read(away)).toBe('u0');
    away.loseTouch();
    expect(read(away)).toBe('u24');
    const behind = held(30);
    const change = (revision: number, index: number) => behind.update({ session_id: 's', view: 's', stamp: `record:${revision}0`, previous: revision - 1, revision, changes: [
      { kind: 'item_upsert', turnId: 'u29', rowId: 'a29', list: 'blocks', index, item: { id: 'x', index, type: 'text', text: 'more' } } as any,
    ] });
    expect(change(2, 5).read).toBe('page');
    change(3, 1);
    expect(behind.position?.stamp).toBe('record:1');
    expect(read(behind)).toBe('u24');
  });

  it('puts older pages before what is shown and names the next one until none is left', () => {
    const rows = held(2, 4);
    expect(rows.before).toBe('u4');
    const [first] = rows.drawn.committed;
    rows.prepend({ turns: turns(2, 4), window: window(2, 4) });
    expect(rows.before).toBe('u2');
    expect(rows.drawn.committed[4]).toBe(first);
    rows.prepend({ turns: turns(0, 2), window: window(0, 2) });
    expect(rows.before).toBeUndefined();
    expect(rows.drawn.committed.map((turn) => turn.id)).toEqual([0, 1, 2, 3, 4, 5].flatMap((at) => [`u${at}`, `a${at}`]));
  });

  it('keeps the older pages over a read of the same branch, and drops them for another', () => {
    const rows = held(2, 4);
    rows.prepend({ turns: turns(2, 4), window: window(2, 4) });
    rows.load({ turns: turns(4, 7), window: window(4, 7, 5) }, false);
    expect(rows.drawn.committed.map((turn) => turn.id)).toEqual([2, 3, 4, 5, 6].flatMap((at) => [`u${at}`, `a${at}`]));
    rows.load({ turns: turns(4, 6), window: window(1, 3, 6) }, false);
    expect(rows.drawn.committed).toHaveLength(4);
    expect(rows.before).toBe('u4');
  });

  it('asks for a page when an update or a text frame was lost, and goes on from it', () => {
    const rows = held(1);
    running(rows);
    expect(rows.update({ session_id: 's', view: 's', stamp: 'record:9', previous: 7, revision: 8, changes: [] }).read).toBe('page');
    expect(text(rows, 5, 'late')).toBe(false);
    rows.notice('a line of the terminal');
    rows.merge({ turns: [{ id: 'u', rows: [user('u'), answer('a', 'running', [{ type: 'text', text: 'all of it' }])] }] as any, window: window(1, 2, 8) });
    // What was lost can be of an older turn: those are read again when they are scrolled to.
    expect(shown(rows)).toEqual(['question u', 'a line of the terminal']);
    expect(rows.before).toBe('u');
    expect(rows.streaming?.text).toBe('all of it');
    expect(rows.update({ session_id: 's', view: 's', stamp: 'record:9', previous: 7, revision: 8, changes: [] }).read).toBeUndefined();
  });

  const stale = (reason: string, previous = 1): any =>
    ({ session_id: 's', view: 's', stamp: 'record:9', previous, revision: previous + 1, changes: [{ kind: 'window_stale', head_id: null, reason }] });
  const drawnIds = (rows: TranscriptRows) => rows.drawn.committed.map((turn) => turn.id);

  it('takes the turns of a page in its order, and drops the ones it no longer has', () => {
    const rows = held(3);
    rows.notice('a line of the terminal');
    const line = drawnIds(rows).at(-1);
    expect(rows.update(stale('structure')).read).toBe('page');
    const card = { id: 'card', rows: [{ id: 'card', role: 'system', rowKind: 'compaction_card', status: 'done', content: 'summary' }] } as any;
    rows.merge({ turns: [...turns(0, 2), card, ...turns(2, 3)], window: window(0, 4, 2) });
    expect(drawnIds(rows)).toEqual(['u0', 'a0', 'u1', 'a1', 'card', 'u2', 'a2', line]);
    rows.merge({ turns: turns(0, 2), window: window(0, 2, 3) });
    expect(drawnIds(rows)).toEqual(['u0', 'a0', 'u1', 'a1', line]);
  });

  it('keeps the older pages over a page of the same turns, and takes no page that does not end where it starts', () => {
    const rows = held(2, 4);
    rows.prepend({ turns: turns(2, 4), window: window(2, 4) });
    rows.merge({ turns: turns(4, 7), window: window(4, 7, 2) });
    expect(drawnIds(rows)).toEqual([2, 3, 4, 5, 6].flatMap((at) => [`u${at}`, `a${at}`]));
    rows.prepend({ turns: turns(0, 1), window: window(0, 1) });
    expect(rows.before).toBe('u2');
  });

  it('keeps the steps of a watched reply over a page that reaches further back', () => {
    const rows = held(1, 3);
    const tool = { type: 'tool', tool: 'read', tool_call_id: 'c', input: '{}', result: 'ok' };
    running(rows, 2, [tool, { type: 'text', text: 'end' }]);
    const done = { id: 'u', rows: [user('u'), answer('a', 'done', [tool, { type: 'text', text: 'end' }])] } as any;
    rows.merge({ turns: [...turns(1, 4), done], window: window(1, 5, 3) });
    expect(drawnIds(rows)).toEqual(['u1', 'a1', 'u2', 'a2', 'u3', 'a3', 'u', 'a']);
    expect(rows.drawn.committed.at(-1)?.blocks).toMatchObject([{ kind: 'tool' }, { kind: 'text', text: 'end' }]);
    expect([rows.olderPages, rows.before]).toEqual([1, 'u1']);
    rows.merge({ turns: turns(3, 4), window: window(3, 4, 2) });
    expect(rows.drawn.committed).toHaveLength(8);
  });

  it('asks for the conversation when its branch changed, also after a lost update', () => {
    expect(held(1).update(stale('branch')).read).toBe('conversation');
    expect(held(1).update(stale('branch', 5)).read).toBe('conversation');
  });

  it('brings nothing back that /clear took away', () => {
    const rows = held(2, 3);
    rows.clear();
    expect(rows.update({ session_id: 's', view: 's', stamp: 'record:9', previous: 1, revision: 2, changes: [
      { kind: 'row_upsert', turnId: 'u4', afterRowId: 'u4', row: answer('a4') as any },
      { kind: 'row_patch', turnId: 'u4', rowId: 'a4', fields: { usage: {} } },
    ] }).read).toBeUndefined();
    expect(shown(rows)).toEqual([]);
    rows.merge({ turns: turns(2, 6), window: window(2, 6, 3) });
    expect(drawnIds(rows)).toEqual(['u5', 'a5']);
    expect(rows.before).toBeUndefined();
  });

  it('shows a message once, with the words that were typed, and keeps its notices after it', () => {
    const rows = new TranscriptRows(vi.fn());
    rows.notice('before');
    rows.sent('local', 'request', 'look at [Image #1]');
    rows.notice('waiting');
    expect(shown(rows)).toEqual(['before', 'look at [Image #1]', 'waiting']);
    rows.merge({ turns: [{ id: 'u', rows: [user('u', { clientRequestId: 'request', content: 'look at /tmp/a.png' })] }] as any, window: window(0, 1) });
    expect(shown(rows)).toEqual(['before', 'look at [Image #1]', 'waiting']);
    expect(rows.holds('local')).toBe(false);
  });

  it('puts the next turn after a message that took no turn', () => {
    const rows = held(0);
    rows.sent('local', 'request', '/usage');
    rows.close();
    rows.notice('12 tokens');
    running(rows);
    expect(shown(rows)).toEqual(['/usage', '12 tokens', 'question u']);
  });

  it('draws the steps of a reply it watched, and a stored one as its text', () => {
    const tool = { type: 'tool', tool: 'read', tool_call_id: 'c', input: '{}', result: 'ok', full_output: { total_lines: 9 } };
    const blocks = [{ type: 'thinking', text: 'why' }, { type: 'text', text: 'one' }, tool, { type: 'text', text: 'two' }];
    const rows = held(0);
    expect(running(rows, 2, blocks).calls).toEqual([{ ...tool, state: 'done' }]);
    expect(rows.streaming?.blocks).toMatchObject([
      { kind: 'thinking', text: 'why', startedAt: expect.any(Number), endedAt: expect.any(Number) }, { kind: 'text', text: 'one' },
      { kind: 'tool', call: { callId: 'c', state: 'done', result: 'ok', totalLines: 9 } }, { kind: 'text', text: 'two' },
    ]);
    rows.load({ turns: [{ id: 'u', rows: [user('u'), answer('a', 'done', blocks)] }] as any, window: window(0, 1, 3) }, false);
    expect(rows.drawn.committed[1]?.blocks).toHaveLength(4);
    rows.load({ turns: [{ id: 'u', rows: [user('u'), answer('a', 'done', blocks)] }] as any, window: window(0, 1, 4) }, false);
    expect(rows.drawn.committed[1]).toEqual({ id: 'a', role: 'assistant', text: 'one\n\ntwo' });
  });

  it('finishes a call by its result, and puts a board on the newest task call', () => {
    const rows = held(0);
    const call = (tool: string, id: string, extra: Frame = {}) => ({ type: 'tool', tool, tool_call_id: id, input: '{}', ...extra });
    running(rows, 2, [call('bash', 'a'), call('task_start', '1'), { type: 'text', text: 'hi' }, call('task_step', '2')]);
    const states = () => rows.streaming?.blocks?.flatMap((block) => (block.kind === 'tool' ? [block.call.state] : []));
    expect(states()).toEqual(['running', 'running', 'running']);
    rows.update({ session_id: 's', view: 's', stamp: 'record:9', previous: 2, revision: 3, changes: [{
      kind: 'item_upsert', turnId: 'u', rowId: 'a', list: 'blocks', index: 0, item: call('bash', 'a', { result: 'no', is_error: true }),
    }] });
    expect(states()).toEqual(['failed', 'running', 'running']);
    const board = [{ subject: 'A', status: 'pending' }];
    rows.board(board, 'Plan');
    expect(rows.streaming?.blocks?.[3]).toMatchObject({ call: { board, boardTitle: 'Plan' } });
    expect(rows.streaming?.blocks?.[1]).not.toHaveProperty('call.board');
  });

  it('hides the output that was withdrawn and shows what follows', () => {
    const rows = held(0);
    running(rows);
    text(rows, 0, 'rejected');
    rows.withdrawOutput();
    expect(rows.streaming).toBeNull();
    rows.frame({ type: 'text', rowId: 'a', itemId: 'text:1', itemIndex: 1, offset: 0, text: 'accepted' });
    expect(rows.streaming?.blocks).toEqual([{ kind: 'text', text: 'accepted' }]);
  });

  it('keeps the running reply over /clear, and an unchanged notice line above it', () => {
    const rows = held(3);
    running(rows);
    text(rows, 0, 'going on');
    rows.clear();
    rows.notice('cleared');
    text(rows, 8, ' still');
    expect(shown(rows)).toEqual(['cleared']);
    expect(rows.streaming?.text).toBe('going on still');
  });
});

describe('a reply that failed', () => {
  const failed = { ...answer('a', 'error', []), errorDetail: '[error] raw', errorReason: 'auth',
    errorHeadline: 'Cursor is not signed in.', errorHeadlineZh: 'Cursor 没有登录。' };
  const failure = (rows: TranscriptRows) => rows.drawn.committed.find((turn) => turn.id === 'a')?.failure;
  const opened = (row: Frame) => {
    const rows = new TranscriptRows(vi.fn());
    rows.load({ turns: [{ id: 'u', rows: [user('u'), row] as any }], window: window(0, 1) }, false);
    return rows;
  };
  const watched = () => {
    const rows = held(1);
    running(rows);
    const pushSystem = vi.fn();
    const ctx = { conversationId: 's', transcript: rows, turn: { replyId: 'a' }, pushSystem, finishTurn: vi.fn() } as any;
    // The error frame comes before the update that settles the row.
    handleChatResponse({ type: 'error', session_id: 's', content: '[error] raw', error_detail: '[error] raw' } as any, ctx, vi.fn());
    rows.update({ session_id: 's', view: 's', stamp: 'record:9', previous: 2, revision: 3, changes: [
      { kind: 'row_upsert', turnId: 'u', afterRowId: 'u', row: failed as any },
    ] });
    expect(pushSystem).not.toHaveBeenCalled();
    return rows;
  };
  it('says why in its own row, the same live and opened again, in both languages', () => {
    expect(failure(watched())).toEqual({ said: 'Cursor is not signed in.', detail: '[error] raw' });
    expect(failure(opened(failed))).toEqual(failure(watched()));
    setLanguage('zh');
    try {
      expect(failure(opened(failed))?.said).toBe('Cursor 没有登录。');
      expect(failure(watched())?.said).toBe('Cursor 没有登录。');
    } finally {
      setLanguage('en');
    }
    const { errorHeadline: _en, errorHeadlineZh: _zh, ...untold } = failed;
    expect(failure(opened(untold))?.said).toBe('This reply could not be completed.');
    expect(failure(opened(answer('a')))).toBeUndefined();
  });
});

describe('a reply on Auto', () => {
  const footnote = (extra: Frame, status = 'done') => {
    const rows = new TranscriptRows(vi.fn());
    rows.load({ turns: [{ id: 'u', rows: [user('u'), { ...answer('a', status), modelRef: 'acme/one', ...extra }] as any }], window: window(0, 1) }, false);
    return [...rows.drawn.committed, ...(rows.drawn.streaming ? [rows.drawn.streaming] : [])].find((turn) => turn.id === 'a')?.footnote;
  };
  it('names its model and why in one line', () => {
    expect(footnote({ autoChoice: { tier: 'balanced', why: 'ordinary' } })).toBe('one · Auto: for an ordinary message');
    expect(footnote({ autoChoice: { tier: 'fast', why: 'backup' }, modelSwitch: [{ model: 'other/big', reason: 'overloaded' }] }))
      .toBe('Auto: in place of the one chosen first · one answered: big was overloaded');
    expect(footnote({})).toBeUndefined();
  });
});
