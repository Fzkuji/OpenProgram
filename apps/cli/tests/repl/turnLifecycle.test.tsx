/** Production REPL input, submission, socket handlers and Stop with an in-memory Worker. */
import { writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, expect, it, vi } from 'vitest';
import { KEYS } from '../keyHarness.js';
import { interactive, output, screen, temporaryState } from './interactiveClient.js';
import { TurnLifecycle } from '../../src/screens/repl/turnLifecycle.js';

temporaryState();

/** The same command under its `client_request_id`, as a transmission of its own. */
function expectRepeat(repeated: Record<string, unknown> | undefined, first: Record<string, unknown> | undefined) {
  expect(repeated).toEqual({ ...first, request_id: expect.any(String) });
  expect(repeated!.request_id).not.toBe(first!.request_id);
  expect(repeated!.request_id).not.toBe(first!.client_request_id);
}

describe('interactive CLI ownership', () => {
  it('keeps Stop on the acknowledged execution after an old acknowledgement', async () => {
    const { view, chats, sendText, ack, messages } = interactive();
    try {
      await sendText('first');
      expect(chats()).toHaveLength(1);
      ack(chats()[0]!.client_request_id, 'mine', 7);
      ack('old-request', 'older', 11);
      await view.type(KEYS.escape);
      await view.settle();
      expect(messages('execution.cancel')).toMatchObject([{ execution_id: 'mine', expected_version: 7 }]);
    } finally { view.unmount(); }
  });

  it('keeps a follow-up queued across an old result and releases it on the confirmed clear', async () => {
    const { view, chats, sendText, ack, reply, emit } = interactive();
    try {
      await sendText('first');
      ack(chats()[0]!.client_request_id, 'mine');
      await sendText('second');
      expect(chats()).toHaveLength(1);
      reply({ type: 'result', execution_id: 'older', msg_id: 'user-older', content: 'old result' });
      await view.settle();
      expect(chats()).toHaveLength(1);
      emit({ type: 'running_task_clear', data: { session_id: 'selected', execution_id: 'mine', run_seq: 9 } });
      await view.settle();
      expect(chats().map(chat => chat.text)).toEqual(['first', 'second']);
    } finally { view.unmount(); }
  });
});

describe('interactive CLI delivery', () => {
  it('uses the request before admission even when a running frame from the last turn arrives', async () => {
    const { view, chats, sendText, messages, emit } = interactive();
    try {
      await sendText('first');
      emit({ type: 'running_task', data: { session_id: 'selected', execution_id: 'old', msg_id: 'prev', run_seq: 2 } });
      await view.type(KEYS.escape);
      await view.settle();
      expect(messages('execution.cancel')).toMatchObject([{ client_request_id: chats()[0]!.client_request_id }]);
    } finally { view.unmount(); }
  });

  it('binds only the current request and ignores lower versions and stale clears', async () => {
    const { view, chats, sendText, messages, emit, ack } = interactive();
    try {
      await sendText('first');
      ack(chats()[0]!.client_request_id, 'mine', 7);
      emit({ type: 'running_task', data: { session_id: 'selected', execution_id: 'mine', status_version: 9, run_seq: 10 } });
      emit({ type: 'execution.updated', execution: { execution_id: 'mine', status_version: 8, status: 'completed' } });
      emit({ type: 'running_task_clear', data: { session_id: 'selected', execution_id: 'mine', run_seq: 9 } });
      await view.type(KEYS.escape);
      await view.settle();
      expect(messages('execution.cancel')).toMatchObject([{ execution_id: 'mine', expected_version: 9 }]);
    } finally { view.unmount(); }
  });

  it('continues the queue after the exact clear even if the streamed result was lost', async () => {
    const { view, chats, sendText, emit, ack } = interactive();
    try {
      await sendText('first');
      ack(chats()[0]!.client_request_id, 'mine');
      await sendText('second');
      emit({ type: 'running_task_clear', data: { session_id: 'selected', execution_id: 'mine', run_seq: 5 } });
      await view.settle();
      expect(chats().map(chat => chat.text)).toEqual(['first', 'second']);
      await view.type(KEYS.escape);
      await view.settle();
      expect(chats()[0]!.client_request_id).not.toEqual(chats()[1]!.client_request_id);
    } finally { view.unmount(); }
  });

  it('never reuses the first execution when the next turn is stopped before ACK', async () => {
    const { view, chats, sendText, ack, reply, messages } = interactive();
    try {
      await sendText('first');
      ack(chats()[0]!.client_request_id, 'mine');
      reply({ type: 'result', execution_id: 'mine', msg_id: 'user-mine', content: 'done' });
      await view.settle();
      await sendText('second');
      await view.type(KEYS.escape);
      await view.settle();
      expect(chats()).toHaveLength(2);
      expect(messages('execution.cancel')).toMatchObject([{ client_request_id: chats()[1]!.client_request_id }]);
    } finally { view.unmount(); }
  });
});

describe('CLI admission receipts and reconnection', () => {
  it('sends one exact retry only on an explicit pending receipt and follows the original execution', async () => {
    const { view, sendText, chats, reply, emit, messages } = interactive();
    try {
      emit({ type: 'session_loaded', data: { id: 'selected', active_branch_id: 'a', messages: [], run_seq: 1 } });
      await view.settle();
      await sendText('unchanged');
      const original = chats()[0]!;
      expect(original.expected_branch_id).toBe('a');
      const request = original.client_request_id;
      await sendText('later');
      for (let i = 0; i < 2; i++) reply({ type: 'error', code: 'request_pending', client_request_id: request,
        retry_after_ms: 100, msg_id: 'temporary', content: 'pending' });
      await vi.waitFor(() => expect(chats()).toHaveLength(2), { interval: 10 });
      expectRepeat(chats()[1], original);
      reply({ type: 'error', code: 'request_admitted', client_request_id: request, msg_id: 'temporary-2',
        original_msg_id: 'original', execution_id: 'original-turn', status: 'running', status_version: 4, content: 'admitted' });
      await view.settle();
      expect(messages('get_run_state')).toMatchObject([{ session_id: 'selected' }]);
      expect(chats()).toHaveLength(2);
      emit({ type: 'run_state', data: { session_id: 'selected', run_active: false, run_seq: 12,
        request_id: messages('get_run_state')[0]!.request_id } });
      await view.settle();
      expect(chats().map(frame => frame.text)).toEqual(['unchanged', 'unchanged', 'later']);
      expect(chats().map(frame => frame.expected_branch_id)).toEqual(['a', 'a', 'a']);
    } finally { view.unmount(); }
  });

  it('does not allow old receipts, unmatched operation errors or cross-session loads to redirect input', async () => {
    const { view, sendText, chats, ack, emit, messages } = interactive();
    try {
      await sendText('mine');
      const id = chats()[0]!.client_request_id;
      ack(id, 'mine');
      emit({ type: 'session_loaded', data: { id: 'other', messages: [], run_task: { execution_id: 'other-exec', status_version: 42 } } });
      emit({ type: 'operation_error', data: { action: 'chat', code: 'handler_error', session_id: 'selected', request_id: 'other-request' } });
      await view.type(KEYS.escape);
      await view.settle();
      expect(messages('execution.cancel')).toMatchObject([{ execution_id: 'mine' }]);
    } finally { view.unmount(); }
  });

  it('keeps an unconfirmed draft visible on disconnect and never sends it again automatically', async () => {
    const { view, sendText, chats, connection, emit } = interactive();
    try {
      await sendText('preserve this');
      connection('disconnected');
      await view.settle();
      connection('connected');
      emit({ type: 'session_loaded', data: { id: 'selected', active_branch_id: null, messages: [], run_active: false, run_seq: 1 } });
      await view.settle();
      expect(chats()).toHaveLength(1);
      expect(view.lastFrame()).toMatch(/unconfirmed/i);
      await sendText('new question');
      expect(chats().map(frame => frame.text)).toEqual(['preserve this', 'new question']);
    } finally { view.unmount(); }
  });

  it('leaves an unsent offline message in the visible queue until this branch is confirmed idle', async () => {
    const { view, connection, sendText, chats, emit } = interactive();
    try {
      await view.settle();
      connection('disconnected');
      await sendText('offline');
      expect(chats()).toHaveLength(0);
      connection('connected');
      await view.settle();
      expect(chats()).toHaveLength(0);
      emit({ type: 'session_loaded', data: { id: 'selected', active_branch_id: null, messages: [], run_active: true,
        run_task: { execution_id: 'peer', msg_id: 'peer-message', status_version: 1 }, run_seq: 2 } });
      await view.settle();
      expect(chats()).toHaveLength(0);
      emit({ type: 'running_task_clear', data: { session_id: 'selected', execution_id: 'peer', run_seq: 3 } });
      await view.settle();
      expect(chats().map(frame => frame.text)).toEqual(['offline']);
    } finally { view.unmount(); }
  });

  it('restores a conflicting draft for editing without executing it again', async () => {
    const { view, chats, sendText, reply } = interactive();
    try {
      await sendText('unaccepted');
      reply({ type: 'error', msg_id: 'different', code: 'request_conflict', content: 'conflict',
        client_request_id: chats()[0]!.client_request_id });
      await view.settle();
      expect(chats()).toHaveLength(1);
      await view.type(KEYS.up);
      await view.type('e');
      await view.type(' amended');
      await view.type(KEYS.enter);
      expect(chats().map(frame => frame.text)).toEqual(['unaccepted', 'unaccepted amended']);
      expect(chats()[0]!.client_request_id).not.toEqual(chats()[1]!.client_request_id);
    } finally { view.unmount(); }
  });
});

describe('late and lost events in the terminal', () => {
  it('consumes an authoritative cancellation after the ACK and ignores a repeated old ACK', async () => {
    const { view, sendText, chats, ack, reply, messages } = interactive();
    try {
      await sendText('active');
      const id = chats()[0]!.client_request_id;
      ack(id, 'mine', 4);
      await sendText('queued');
      reply({ type: 'error', code: 'request_admitted', msg_id: 'receipt', original_msg_id: 'user-mine',
        execution_id: 'mine', status_version: 5, status: 'cancelled', client_request_id: id });
      await view.settle();
      expect(chats().map(f => f.text)).toEqual(['active', 'queued']);
      ack(id, 'mine', 4);
      await view.type(KEYS.escape);
      await view.settle();
      expect(messages('execution.cancel')).toMatchObject([{ client_request_id: chats()[1]!.client_request_id }]);
    } finally { view.unmount(); }
  });

  it('keeps the original request on explicit retry after losing its acknowledgement', async () => {
    const { view, sendText, chats, connection, emit } = interactive();
    try {
      emit({ type: 'session_loaded', data: { id: 'selected', active_branch_id: 'a', messages: [], run_seq: 1 } });
      await view.settle();
      await sendText('keep my id');
      expect(chats()[0]!.expected_branch_id).toBe('a');
      connection('disconnected');
      await view.settle();
      connection('connected');
      emit({ type: 'session_loaded', data: { id: 'selected', active_branch_id: 'b', messages: [], run_active: false, run_seq: 3 } });
      await view.settle();
      expect(view.lastFrame()).not.toMatch(/unconfirmed/i);
      expect(chats()).toHaveLength(1);
      emit({ type: 'session_loaded', data: { id: 'selected', active_branch_id: 'a', messages: [], run_active: false, run_seq: 4 } });
      await view.settle();
      await view.type(KEYS.up);
      await view.type('e');
      await view.type(KEYS.enter);
      expect(chats()).toHaveLength(2);
      expectRepeat(chats()[1], chats()[0]);
    } finally { view.unmount(); }
  });

  it('recovers a new draft after reconnect when the provisional conversation was never stored', async () => {
    const { view, sendText, chats, connection, emit } = interactive('local_unstored');
    try {
      await sendText('first');
      connection('disconnected');
      await view.settle();
      connection('connected');
      emit({ type: 'operation_error', data: { action: 'load_session', code: 'session_not_found', session_id: 'local_unstored' } });
      await view.settle();
      await sendText('different');
      expect(chats().map(f => f.text)).toEqual(['first', 'different']);
    } finally { view.unmount(); }
  });

  it('never sends the selected branch’s queued input into another branch', async () => {
    const { view, sendText, chats, ack, emit } = interactive();
    try {
      await view.settle();
      const load = (branch: string, run_seq: number) => emit({ type: 'session_loaded', data: {
        id: 'selected', messages: [], run_active: false, active_branch_id: branch, run_seq,
      } });
      load('a', 1);
      await view.settle();
      await sendText('first');
      ack(chats()[0]!.client_request_id, 'mine');
      await sendText('stay on a');
      load('b', 2);
      await view.settle();
      expect(chats()).toHaveLength(1);
      load('a', 3);
      await view.settle();
      expect(chats().map(f => f.text)).toEqual(['first', 'stay on a']);
      expect(chats().map(f => f.expected_branch_id)).toEqual(['a', 'a']);
    } finally { view.unmount(); }
  });
});

describe('receipt boundaries', () => {
  it('will not consume a different reply on the same user message', async () => {
    const { view, sendText, chats, reply, emit } = interactive();
    try {
      await sendText('first');
      const request = chats()[0]!.client_request_id;
      emit({ type: 'chat_ack', data: {
        session_id: 'selected', client_request_id: request, msg_id: 'u', reply_id: 'a', execution_id: 'turn', status_version: 1,
      } });
      await sendText('queued');
      reply({ type: 'result', msg_id: 'u', assistant_msg_id: 'other', content: 'foreign' });
      await view.settle();
      expect(chats()).toHaveLength(1);
      reply({ type: 'result', msg_id: 'u', assistant_msg_id: 'a', content: 'my answer' });
      await view.settle();
      expect(chats()).toHaveLength(2);
    } finally { view.unmount(); }
  });

  it('ignores the idle snapshot of an earlier receipt when a newer turn owns the queue', async () => {
    const { view, sendText, chats, reply, emit, ack } = interactive();
    try {
      await sendText('first');
      reply({ type: 'error', code: 'request_admitted', msg_id: 'receipt', original_msg_id: 'u1',
        execution_id: 'old', status_version: 2, status: 'running', client_request_id: chats()[0]!.client_request_id });
      reply({ type: 'result', msg_id: 'u1', execution_id: 'old', content: 'first answer' });
      await view.settle();
      await sendText('second');
      ack(chats()[1]!.client_request_id, 'new', 3);
      await sendText('must wait');
      emit({ type: 'run_state', data: { session_id: 'selected', run_seq: 1, run_active: false } });
      await view.settle();
      expect(chats()).toHaveLength(2);
      emit({ type: 'running_task_clear', data: { session_id: 'selected', execution_id: 'new', run_seq: 2 } });
      await view.settle();
      expect(chats()).toHaveLength(3);
    } finally { view.unmount(); }
  });

  it('leaves no retry on Stop or disconnect while admission is pending', async () => {
    const { view, sendText, chats, reply, connection, messages } = interactive();
    try {
      await sendText('do not repeat');
      reply({ type: 'error', code: 'request_pending', msg_id: 'receipt', retry_after_ms: 400,
        client_request_id: chats()[0]!.client_request_id });
      await view.type(KEYS.escape);
      await view.settle();
      expect(messages('execution.cancel')).toHaveLength(1);
      connection('disconnected');
      connection('connected');
      await new Promise(resolve => setTimeout(resolve, 450));
      expect(chats()).toHaveLength(1);
    } finally { view.unmount(); }
  });
});

describe('snapshot isolation', () => {
  it('requires the current read id even if the newer turn also requested a snapshot', async () => {
    const { view, sendText, chats, messages, emit, reply } = interactive();
    try {
      const admitted = (id: number) => reply({
        type: 'error', code: 'request_admitted', status: 'running', status_version: 3,
        msg_id: 'receipt', original_msg_id: 'm' + id, execution_id: 'e' + id,
        client_request_id: chats()[id]!.client_request_id,
      });
      await sendText('one');
      admitted(0);
      reply({ type: 'result', msg_id: 'm0', execution_id: 'e0', content: 'done' });
      await view.settle();
      await sendText('two');
      admitted(1);
      await sendText('three');
      const reads = messages('get_run_state');
      expect(reads).toHaveLength(2);
      const idle = (i: number) => emit({ type: 'run_state', data: {
        session_id: 'selected', request_id: reads[i]!.request_id, run_seq: i + 1, run_active: false,
      } });
      idle(0);
      await view.settle();
      expect(chats()).toHaveLength(2);
      idle(1);
      await view.settle();
      expect(chats()).toHaveLength(3);
    } finally { view.unmount(); }
  });

  it('does not accept a boot-time session load over an acknowledged send', async () => {
    const { view, sendText, chats, ack, emit } = interactive();
    try {
      await sendText('active');
      ack(chats()[0]!.client_request_id, 'exec', 2);
      await sendText('follow-up');
      emit({ type: 'session_loaded', data: { id: 'selected', run_active: false, run_seq: 3, messages: [] } });
      await view.settle();
      expect(chats()).toHaveLength(1);
    } finally { view.unmount(); }
  });
});

describe('resumed sessions', () => {
  it('targets the new foreground execution after reconnect when the previous clear was lost', async () => {
    const { view, sendText, chats, ack, connection, messages, emit } = interactive();
    try {
      await sendText('old');
      ack(chats()[0]!.client_request_id, 'old', 8);
      connection('disconnected');
      connection('connected');
      emit({ type: 'session_loaded', data: {
        id: 'selected', active_branch_id: null, messages: [], run_active: true, run_seq: 2,
        run_task: { msg_id: 'new-message', execution_id: 'new', status_version: 1 },
      } });
      await view.settle();
      await view.type(KEYS.escape);
      expect(messages('execution.cancel')).toMatchObject([{ execution_id: 'new', expected_version: 1 }]);
    } finally { view.unmount(); }
  });

  it('carries the entire offline queue to the id assigned to its new conversation', async () => {
    const { view, sendText, chats, connection, emit } = interactive(null);
    try {
      connection('disconnected');
      await view.settle();
      await sendText('first');
      await sendText('second');
      expect(chats()).toHaveLength(0);
      connection('connected');
      await view.settle();
      const first = chats()[0]!;
      expect(first.session_id).toMatch(/^local_/);
      expect(first.expected_branch_id).toBeNull();
      emit({ type: 'chat_ack', data: {
        session_id: first.session_id, client_request_id: 'late', msg_id: 'old', execution_id: 'old', admitted_branch_id: 'other',
      } });
      emit({ type: 'chat_ack', data: {
        session_id: first.session_id, client_request_id: first.client_request_id, msg_id: 'm', execution_id: 'e', admitted_branch_id: 'new',
      } });
      emit({ type: 'chat_response', data: {
        type: 'result', session_id: first.session_id, execution_id: 'e', msg_id: 'm', content: 'answer',
      } });
      await view.settle();
      expect(chats().map(f => [f.text, f.session_id])).toEqual([['first', first.session_id], ['second', first.session_id]]);
      expect(chats()[1]!.expected_branch_id).toBe('new');
    } finally { view.unmount(); }
  });
});

describe('command settlement', () => {
  it('releases the queue from a matching already-terminal Stop rejection even if the final event was missed', async () => {
    const { view, sendText, chats, ack, messages, emit } = interactive();
    try {
      await sendText('active');
      ack(chats()[0]!.client_request_id, 'e', 4);
      await sendText('queued');
      await view.type(KEYS.escape);
      const command = messages('execution.cancel')[0]!.command_id;
      const stopped = (id: unknown, execution: string, v: number) => emit({
        type: 'execution.command.updated', data: {
          command: {
            command_id: id, status: 'rejected', rejection_code: 'already_terminal', execution_id: execution,
            latest_snapshot: { execution_id: execution, session_id: 'selected', status_version: v, status: 'cancelled' },
          },
        },
      });
      stopped('someone-else', 'e', 15);
      stopped(command, 'wrong', 12);
      stopped(command, 'e', 3);
      await view.settle();
      expect(chats()).toHaveLength(1);
      stopped(command, 'e', 5);
      await view.settle();
      expect(chats().map(f => f.text)).toEqual(['active', 'queued']);
    } finally { view.unmount(); }
  });

  it('requires the same message even when a result carries the right execution id', async () => {
    const { view, sendText, chats, ack, reply } = interactive();
    try {
      await sendText('question');
      ack(chats()[0]!.client_request_id, 'e', 4);
      await sendText('other');
      reply({ type: 'result', msg_id: 'stale', execution_id: 'e', content: 'bad' });
      await view.settle();
      expect(chats()).toHaveLength(1);
      reply({ type: 'result', msg_id: 'user-e', execution_id: 'e', content: 'ok' });
      await view.settle();
      expect(chats()).toHaveLength(2);
    } finally { view.unmount(); }
  });
});

describe('selected session controls', () => {
  it('reports an interrupted branch rename and never repeats it on reconnect', async () => {
    const { view, sendText, messages, emit, connection } = interactive('rename');
    try {
      emit({ type: 'session_loaded', data: { id: 'rename', active_branch_id: 'a', messages: [], run_seq: 1 } });
      await view.settle();
      await sendText('/branch rename revised');
      expect(messages('rename_branch')).toMatchObject([{ expected_branch_id: 'a' }]);
      connection('disconnected');
      await view.settle();
      expect(view.lastFrame()).toMatch(/unconfirmed/i);
      connection('connected');
      await view.settle();
      emit({ type: 'branch_renamed', data: { ...messages('rename_branch')[0], ok: true } });
      await view.settle();
      expect(messages('rename_branch')).toHaveLength(1);
      expect(view.lastFrame()).not.toContain('Renamed current branch');
    } finally { view.unmount(); }
  });

  it('invalidates an open picker after another client switches away and back', async () => {
    const { view, sendText, messages, emit } = interactive('open-picker');
    const read = async (active_branch_id: string, run_seq: number) => {
      emit({ type: 'session_loaded', data: { id: 'open-picker', messages: [], active_branch_id, run_seq, run_active: false } });
      await view.settle();
    };
    try {
      await read('a', 1);
      await sendText('/project');
      const projects = messages('list_projects')[0]!;
      emit({ type: 'projects_list', data: { ...projects, status: 'ready', projects: [{ id: 'old', name: 'Old' }] } });
      await view.settle();
      await read('b', 2);
      await read('a', 3);
      await view.type(KEYS.enter);
      expect(messages('move_session_to_project')).toEqual([]);
    } finally { view.unmount(); }
  });

  it('drops a delayed harness list after leaving a branch and ignores switches while waiting', async () => {
    const calls: unknown[] = [];
    let respond!: (response: Response) => void;
    vi.stubGlobal('fetch', vi.fn(async (url: unknown, init?: RequestInit) => {
      if (String(url).split('?')[0]!.endsWith('/api/harnesses')) return new Promise<Response>(resolve => { respond = resolve; });
      if (String(url).endsWith('/harness')) calls.push(init?.body);
      return Response.json({});
    }));
    const { view, sendText, messages, emit } = interactive('http-picker');
    try {
      emit({ type: 'session_loaded', data: { id: 'http-picker', active_branch_id: 'a', messages: [], run_seq: 1 } });
      await view.settle();
      await sendText('/harness');
      expect(respond).toBeTypeOf('function');
      await sendText('/branch checkout b');
      await sendText('/harness native');
      emit({ type: 'branch_checked_out', data: { ...messages('checkout_branch')[0], active_branch_id: 'b', ok: true } });
      await view.settle();
      const request_id = messages('load_session').at(-1)!.request_id;
      emit({ type: 'session_loaded', data: { id: 'http-picker', active_branch_id: 'b', messages: [], request_id, run_seq: 2 } });
      await view.settle();
      emit({ type: 'session_loaded', data: { id: 'http-picker', active_branch_id: 'a', messages: [], run_seq: 3 } });
      await view.settle();
      respond(Response.json({ harnesses: [] }));
      await view.settle();
      await view.type(KEYS.enter);
      expect(calls).toEqual([]);
    } finally { view.unmount(); }
  });

  it('ignores a late branch picker after A to B to A', async () => {
    const { view, sendText, messages, emit } = interactive('aba');
    const load = async (active_branch_id: string, run_seq: number, request_id?: unknown) => {
      emit({ type: 'session_loaded', data: { id: 'aba', active_branch_id, messages: [], request_id, run_seq, run_active: false } });
      await view.settle();
    };
    try {
      await load('a', 1);
      await sendText('/branch');
      const first = messages('list_branches').at(-1)!;
      for (const [index, id] of ['b', 'a'].entries()) {
        await sendText('/branch checkout ' + id);
        emit({ type: 'branch_checked_out', data: { ...messages('checkout_branch').at(-1), active_branch_id: id, ok: true } });
        await view.settle();
        await load(id, index + 2, messages('load_session').at(-1)?.request_id);
      }
      emit({ type: 'branches_list', data: { ...first, branches: [{ head_msg_id: 'obsolete', name: 'Old' }] } });
      await view.settle();
      await view.type(KEYS.enter);
      await view.settle();
      expect(messages('checkout_branch').map(m => m.head_msg_id)).toEqual(['b', 'a']);
      await sendText('/branch');
      const fresh = messages('list_branches').at(-1)!;
      expect(fresh.request_id).not.toBe(first.request_id);
      emit({ type: 'branches_list', data: { ...fresh, branches: [{ head_msg_id: 'fresh', name: 'New' }] } });
      await view.settle();
      await view.type(KEYS.enter);
      expect(messages('checkout_branch').map(m => m.head_msg_id)).toEqual(['b', 'a', 'fresh']);
    } finally { view.unmount(); }
  });

  it('blocks implicit branch rename both before checkout confirmation and before the matching read', async () => {
    const { view, sendText, messages, emit } = interactive('switch');
    try {
      emit({ type: 'session_loaded', data: { id: 'switch', active_branch_id: 'a', messages: [], run_seq: 1 } });
      await view.settle();
      await sendText('/branch checkout b');
      await sendText('/branch rename current');
      expect(messages('rename_branch')).toEqual([]);
      emit({ type: 'branch_checked_out', data: { ...messages('checkout_branch')[0], active_branch_id: 'b', ok: true } });
      await view.settle();
      await sendText('/branch rename');
      await sendText('/branches rename still-waiting');
      await sendText('/sandbox on');
      expect(messages('auto_name_branch')).toEqual([]);
      expect(messages('rename_branch')).toEqual([]);
      expect(messages('set_sandbox')).toEqual([]);
      const request_id = messages('load_session').at(-1)?.request_id;
      emit({ type: 'session_loaded', data: { id: 'switch', active_branch_id: 'b', messages: [], request_id, run_seq: 2, run_active: false } });
      await view.settle();
      await sendText('/branch rename selected');
      expect(messages('rename_branch')).toMatchObject([{ session_id: 'switch', name: 'selected', expected_branch_id: 'b' }]);
    } finally { view.unmount(); }
  });

  it('submits the native harness from the actual picker when no external engine is installed', async () => {
    const posts: unknown[] = [];
    vi.stubGlobal('fetch', vi.fn(async (url: unknown, init?: RequestInit) => {
      if (String(url).split('?')[0]!.endsWith('/api/harnesses')) return Response.json({ harnesses: [] });
      if (String(url).endsWith('/api/sessions/selected/harness')) {
        posts.push(JSON.parse(String(init?.body)));
        return Response.json({ session_id: 'selected', switched: true, branch_id: 'a', chat: { harness: null } });
      }
      return Response.json({});
    }));
    const { view, sendText, emit } = interactive();
    try {
      emit({ type: 'session_loaded', data: { id: 'selected', messages: [], active_branch_id: 'a' } });
      await view.settle();
      await sendText('/harness');
      await view.settle();
      await view.type(KEYS.enter);
      await view.settle();
      expect(posts).toEqual([{ harness: 'openprogram', branch_id: 'a' }]);
    } finally { view.unmount(); }
  });

  it('moves and checks out only a directly confirmed picker row', async () => {
    const { view, sendText, emit, messages, chats } = interactive();
    try {
      await sendText('/project');
      const projects = messages('list_projects')[0]!;
      emit({ type: 'projects_list', data: { ...projects, status: 'ready', projects: [{ id: 'p', name: 'P' }] } });
      await view.settle();
      await view.type(KEYS.enter);
      const moves = messages('move_session_to_project');
      expect(moves).toMatchObject([{ session_id: 'selected', project_id: 'p', request_id: expect.any(String) }]);
      emit({ type: 'session_moved', data: { ...moves[0], ok: false, error: 'busy' } });
      await view.settle();
      await sendText('/branch');
      const branches = messages('list_branches')[0]!;
      expect(branches.include_graph).toBe(false);
      emit({ type: 'branches_list', data: { ...branches, branches: [{ head_msg_id: 'm', name: 'Main' }] } });
      await view.settle();
      await view.type(KEYS.enter);
      const switches = messages('checkout_branch');
      expect(switches).toMatchObject([{ session_id: 'selected', head_msg_id: 'm', request_id: expect.any(String) }]);
      emit({ type: 'operation_error', data: { ...switches[0], code: 'not_allowed' } });
      await view.settle();
      await sendText('after refusal');
      expect(chats()).toMatchObject([{ session_id: 'selected', text: 'after refusal' }]);
    } finally { view.unmount(); }
  });

  it('reads once after an uncertain checkout and never repeats a write before that read', async () => {
    const { view, sendText, emit, messages, chats } = interactive();
    try {
      await sendText('/branch checkout first');
      const before = messages('load_session').length;
      emit({ type: 'operation_error', data: { ...messages('checkout_branch')[0], code: 'handler_error' } });
      await view.settle();
      const reads = messages('load_session');
      expect(reads).toHaveLength(before + 1);
      const request_id = reads.at(-1)!.request_id;
      expect(request_id).toBeTruthy();
      await sendText('/branch checkout second');
      expect(messages('checkout_branch')).toHaveLength(1);
      emit({ type: 'session_loaded', data: { id: 'selected', request_id, messages: [], active_branch_id: 'first', run_active: false } });
      await view.settle();
      await sendText('after state read');
      expect(chats()).toMatchObject([{ session_id: 'selected', text: 'after state read' }]);
    } finally { view.unmount(); }
  });

  it('keeps the new conversation when a late deletion and its broadcast arrive', async () => {
    const { view, sendText, emit, messages, chats } = interactive();
    try {
      await sendText('/delete');
      const request = messages('delete_session')[0]!;
      await sendText('/new');
      await sendText('first in new');
      const current = chats()[0]!.session_id;
      emit({ type: 'session_deleted', session_id: 'selected' });
      emit({ type: 'session_delete_result', data: { ...request, status: 'deleted' } });
      await view.settle();
      await view.type(KEYS.escape);
      expect(current).not.toBe('selected');
      expect(messages('execution.cancel')).toMatchObject([{ session_id: current }]);
    } finally { view.unmount(); }
  });
});

describe('branch transition', () => {
  const load = (branch: string, seq: number, task?: object, request_id?: unknown) => ({
    type: 'session_loaded', data: {
      id: 'selected', messages: [], active_branch_id: branch, run_seq: seq, request_id,
      run_active: !!task, run_task: task,
    },
  });

  it('keeps a branch refusal editable only on the branch that submitted the text', async () => {
    const { view, sendText, chats, reply, emit } = interactive();
    try {
      emit(load('a', 1));
      await view.settle();
      await sendText('bound draft');
      const request = chats()[0]!;
      const refusal = { type: 'error', code: 'branch_config_conflict', msg_id: 'receipt',
        content: 'The selected branch changed. Reload it before sending.' };
      reply({ ...refusal, client_request_id: 'older' });
      await view.settle();
      expect(view.lastFrame()).not.toContain('Not sent');
      reply({ ...refusal, client_request_id: request.client_request_id });
      await view.settle();
      expect(view.lastFrame()).toContain('Not sent');
      emit(load('b', 2));
      await view.settle();
      expect(view.lastFrame()).not.toContain('bound draft');
      expect(chats()).toHaveLength(1);
      emit(load('a', 3));
      await view.settle();
      expect(chats()).toHaveLength(1);
      await view.type(KEYS.up);
      await view.type('e');
      await view.type(KEYS.enter);
      expect(chats()).toMatchObject([
        { text: 'bound draft', expected_branch_id: 'a' },
        { text: 'bound draft', expected_branch_id: 'a' },
      ]);
      expect(chats()[1]!.client_request_id).not.toBe(request.client_request_id);
    } finally { view.unmount(); }
  });

  it('keeps an unread conversation queued through a failed or incomplete read', async () => {
    const { view, sendText, chats, emit } = interactive('selected', { loaded: false });
    try {
      await sendText('waiting for read');
      emit({ type: 'operation_error', data: { action: 'load_session', code: 'handler_error', session_id: 'selected' } });
      emit({ type: 'session_loaded', data: { id: 'selected', messages: [], run_active: false } });
      await view.settle();
      expect(chats()).toHaveLength(0);
      await view.type(KEYS.up);
      await view.type('e');
      await view.type(' edited');
      await view.type(KEYS.enter);
      expect(chats()).toHaveLength(0);
      emit(load('read-branch', 2));
      await view.settle();
      expect(chats()).toMatchObject([{ text: 'waiting for read edited', expected_branch_id: 'read-branch' }]);
    } finally { view.unmount(); }
  });

  it('holds a new draft’s follow-up when reconnecting to a branch that did not confirm admission', async () => {
    const { view, sendText, chats, emit, connection } = interactive(null);
    try {
      await sendText('first unpublished');
      const original = chats()[0]!;
      const session_id = original.session_id;
      await sendText('private follow-up');
      connection('disconnected');
      await view.settle();
      connection('connected');
      emit({ type: 'session_loaded', data: {
        id: session_id, messages: [], active_branch_id: 'other', run_active: false, run_seq: 3,
      } });
      await view.settle();
      expect(chats()).toHaveLength(1);
      await view.type(KEYS.up);
      await view.type('e');
      await view.type(' revised');
      await view.type(KEYS.enter);
      expect(chats()[1]).toMatchObject({ text: 'private follow-up revised', expected_branch_id: 'other' });
      emit({ type: 'chat_ack', data: {
        session_id, client_request_id: chats()[1]!.client_request_id, msg_id: 'later', execution_id: 'later',
      } });
      emit({ type: 'chat_response', data: {
        session_id, type: 'result', msg_id: 'later', execution_id: 'later', content: 'done',
      } });
      await view.settle();
      await view.type(KEYS.up);
      await view.type('e');
      await view.type(KEYS.enter);
      expectRepeat(chats()[2], original);
      emit({ type: 'chat_response', data: {
        session_id, type: 'error', code: 'request_admitted', client_request_id: original.client_request_id,
        admitted_branch_id: 'original', original_msg_id: 'm1', execution_id: 'ex1', status: 'completed', status_version: 5,
      } });
      await view.settle();
      await sendText('continue here');
      expect(chats()[3]).toMatchObject({ text: 'continue here', expected_branch_id: 'other' });
    } finally { view.unmount(); }
  });

  it('binds a branchless draft only to a matching durable admission receipt', async () => {
    const { view, sendText, chats, reply, emit, messages } = interactive();
    try {
      await sendText('first');
      const original = chats()[0]!;
      expect(original.expected_branch_id).toBeNull();
      await sendText('follow up');
      const receipt = { type: 'error', code: 'request_admitted', msg_id: 'envelope', original_msg_id: 'original',
        execution_id: 'admitted-turn', status: 'running', status_version: 4 };
      reply({ ...receipt, client_request_id: 'late', admitted_branch_id: 'wrong' });
      reply({ ...receipt, client_request_id: original.client_request_id, admitted_branch_id: 'materialized' });
      const read = messages('get_run_state')[0]!;
      emit({ type: 'run_state', data: { session_id: 'selected', run_active: false, run_seq: 2, request_id: read.request_id } });
      await view.settle();
      expect(chats()).toMatchObject([
        { text: 'first', expected_branch_id: null },
        { text: 'follow up', expected_branch_id: 'materialized' },
      ]);
    } finally { view.unmount(); }
  });

  it('keeps a blocked draft in its branch while it is being edited', async () => {
    const { view, sendText, chats, reply, emit, ack } = interactive();
    try {
      emit(load('a', 1));
      await view.settle();
      await sendText('private text');
      reply({ type: 'error', msg_id: 'receipt', code: 'request_conflict', content: 'conflict',
        client_request_id: chats()[0]!.client_request_id });
      await view.settle();
      await view.type(KEYS.up);
      await view.type('e');
      emit(load('b', 2));
      await view.settle();
      await sendText('new branch');
      expect(chats().map(f => f.text)).toEqual(['private text', 'new branch']);
      ack(chats()[1]!.client_request_id, 'b');
      reply({ type: 'result', msg_id: 'user-b', content: 'done' });
      emit(load('a', 3));
      await view.settle();
      await view.type(' edited');
      await view.type(KEYS.enter);
      expect(chats()[2]!.text).toBe('private text edited');
    } finally { view.unmount(); }
  });

  it('waits for a read of the checked-out branch before dispatching queued input', async () => {
    const { view, sendText, chats, ack, emit, messages } = interactive();
    try {
      emit(load('a', 1));
      await view.settle();
      await sendText('first');
      ack(chats()[0]!.client_request_id, 'mine');
      await sendText('stay');
      emit(load('b', 2));
      await view.settle();
      await sendText('/branches checkout a');
      const checkout = messages('checkout_branch').at(-1)!;
      const before = messages('load_session').length;
      for (const request_id of [undefined, 'old-checkout']) {
        emit({ type: 'branch_checked_out', data: { action: 'checkout_branch', session_id: 'selected', head_msg_id: 'a', ok: true, active_branch_id: 'a', request_id } });
      }
      await view.settle();
      expect(messages('load_session')).toHaveLength(before);
      emit({ type: 'branch_checked_out', data: { action: 'checkout_branch', session_id: 'selected', head_msg_id: 'a', ok: true, active_branch_id: 'a', request_id: checkout.request_id } });
      await view.settle();
      expect(chats()).toHaveLength(1);
      const read = messages('load_session').at(-1)!.request_id;
      expect(read).toBeTruthy();
      emit(load('b', 4, undefined, 'unrelated'));
      emit(load('a', 3, { execution_id: 'mine', msg_id: 'user-mine', status_version: 4 }, read));
      await view.settle();
      expect(chats()).toHaveLength(1);
      emit({ type: 'running_task_clear', data: { session_id: 'selected', execution_id: 'mine', run_seq: 5 } });
      await view.settle();
      expect(chats().map(f => f.text)).toEqual(['first', 'stay']);
    } finally { view.unmount(); }
  });

  it('retains unsent attachment bytes only for the draft that attached them', async () => {
    const { view, sendText, chats, reply, emit, ack } = interactive();
    try {
      const image = join(process.env.OPENPROGRAM_STATE_DIR!, 'draft.png');
      writeFileSync(image, Buffer.from([1, 2, 3]));
      emit(load('a', 1));
      await view.settle();
      await view.type('review ');
      await view.type(KEYS.paste(image));
      emit(load('b', 2));
      await view.settle();
      await sendText('elsewhere');
      expect(chats()[0]!.text).toBe('elsewhere');
      expect(chats()[0]!.attachments).toBeUndefined();
      ack(chats()[0]!.client_request_id, 'b');
      reply({ type: 'result', msg_id: 'user-b', content: 'done' });
      emit(load('a', 3));
      await view.settle();
      await view.type(KEYS.enter);
      expect(chats()[1]!.text).toContain('review');
      expect(chats()[1]!.attachments).toHaveLength(1);
    } finally { view.unmount(); }
  });
});

describe('first branch read', () => {
  it.each([false, true])('adopts a provisional editor without losing input, attached=%s', async attach => {
    const { view, sendText, chats, emit } = interactive('unassigned', { loaded: false });
    try {
      await view.type('first part');
      if (attach) {
        const image = join(process.env.OPENPROGRAM_STATE_DIR!, 'first.png');
        writeFileSync(image, Buffer.from([1, 2, 3]));
        await view.type(KEYS.paste(image));
      }
      emit({ type: 'session_loaded', data: {
        id: 'unassigned', messages: [], active_branch_id: 'a', run_seq: 1, run_active: false,
      } });
      await view.settle();
      await sendText('second');
      expect(chats()[0]!.text).toMatch(/^first part.*second$/);
      expect(chats()[0]!.attachments ?? []).toHaveLength(attach ? 1 : 0);
    } finally { view.unmount(); }
  });
});

describe('conversation read recovery', () => {
  it.each(['failed', 'incomplete', 'stale'])('recovers from %s run snapshots without resending the message', async kind => {
    const { view, sendText, messages, chats, reply, emit } = interactive();
    try {
      await sendText('accepted');
      await sendText('following');
      reply({ type: 'error', code: 'request_admitted', client_request_id: chats()[0]!.client_request_id,
        original_msg_id: 'user-first', execution_id: 'first', status: 'running', status_version: 3 });
      const snapshot = messages('get_run_state').at(-1)!;
      const count = messages('load_session').length;
      emit({ type: 'operation_error', data: { ...snapshot, request_id: 'old', code: 'handler_error' } });
      expect(messages('load_session')).toHaveLength(count);
      if (kind === 'failed') {
        emit({ type: 'operation_error', data: { ...snapshot, code: 'handler_error' } });
      } else if (kind === 'incomplete') {
        emit({ type: 'run_state', data: { ...snapshot, run_active: true, run_task: null, run_seq: 2 } });
      } else {
        emit({ type: 'running_task', data: {
          session_id: 'selected', execution_id: 'first', msg_id: 'user-first', run_seq: 3,
        } });
        emit({ type: 'run_state', data: { ...snapshot, run_active: false, run_seq: 2 } });
      }
      expect(messages('load_session')).toHaveLength(count + 1);
      emit({ type: 'run_state', data: { ...snapshot, run_active: false, run_seq: 5 } });
      await view.settle();
      expect(chats()).toHaveLength(1);
      emit({ type: 'session_loaded', data: {
        id: 'selected', active_branch_id: null, messages: [], run_active: false, run_seq: 4,
      } });
      await view.settle();
      expect(chats().map(chat => chat.text)).toEqual(['accepted', 'following']);
    } finally { view.unmount(); }
  });

  it('expires an unanswered snapshot only while the same execution owns the read', () => {
    vi.useFakeTimers();
    const turn = new TurnLifecycle();
    const timeout = vi.fn();
    try {
      turn.running({ session_id: 's', execution_id: 'first' });
      turn.requestSnapshot(timeout);
      turn.finish();
      turn.running({ session_id: 's', execution_id: 'second' });
      const fresh = turn.requestSnapshot(timeout);
      vi.advanceTimersByTime(20_001);
      expect(timeout).toHaveBeenCalledOnce();
      expect(turn.takeSnapshot(fresh)).toBe(false);
      expect(turn.executionId).toBe('second');
    } finally { turn.detach(); vi.useRealTimers(); }
  });

  it('owns resume reads and rejects a branchless reply for a previously identified selection', async () => {
    const { view, sendText, messages, chats, emit } = interactive();
    try {
      await sendText('/resume');
      emit({ type: 'sessions_list', data: [{ id: 'other', title: 'Other conversation' }] });
      await view.settle();
      await view.type(KEYS.enter);
      const resume = messages('load_session').at(-1)!;
      expect(resume).toMatchObject({ session_id: 'other', request_id: expect.any(String) });
      emit({ type: 'session_loaded', data: {
        id: 'other', request_id: resume.request_id, active_branch_id: 'read', messages: [], run_active: false,
      } });
      await view.settle();
      await sendText('/resume');
      await view.type(KEYS.enter);
      const again = messages('load_session').at(-1)!;
      expect(again.request_id).not.toBe(resume.request_id);
      await sendText('wait until known');
      emit({ type: 'session_loaded', data: {
        id: 'other', request_id: again.request_id, messages: [], run_active: false,
      } });
      await view.settle();
      expect(chats()).toHaveLength(0);
      await vi.waitFor(() => expect(messages('load_session').at(-1)!.request_id).not.toBe(again.request_id),
        { timeout: 2000, interval: 10 });
      emit({ type: 'session_loaded', data: {
        id: 'other', active_branch_id: 'read', messages: [], run_active: false,
      } });
      await view.settle();
      expect(chats()).toMatchObject([{ session_id: 'other', text: 'wait until known', expected_branch_id: 'read' }]);
    } finally { view.unmount(); }
  });

  it.each(['startup', 'checkout'])('retries a failed %s read without accepting late replies', async mode => {
    const { view, sendText, chats, emit, messages } = interactive('selected', { loaded: mode === 'checkout' });
    try {
      if (mode === 'checkout') {
        await sendText('/branches checkout right');
        emit({ type: 'branch_checked_out', data: {
          ...messages('checkout_branch').at(-1), active_branch_id: 'right', ok: true,
        } });
        await view.settle();
      }
      const reads = () => messages('load_session');
      const count = reads().length;
      const failed = reads().at(-1)!;
      expect(failed.request_id).toBeTruthy();
      await sendText('waiting for right');
      emit({ type: 'operation_error', data: { ...failed, code: 'session_read_failed', retryable: true } });
      await vi.waitFor(() => expect(reads().length).toBe(count + 1), { timeout: 2000, interval: 10 });
      const retry = reads().at(-1)!;
      expect(retry.request_id).not.toBe(failed.request_id);
      const loaded = (request_id: unknown, active_branch_id: string, run_seq: number) => emit({
        type: 'session_loaded', data: { id: 'selected', active_branch_id, messages: [], run_active: false, run_seq, request_id },
      });
      loaded(failed.request_id, 'left', 4);
      loaded(null, 'left', 5);
      await view.settle();
      expect(chats()).toHaveLength(0);
      loaded(retry.request_id, 'right', 3);
      await view.settle();
      expect(chats()).toMatchObject([{ text: 'waiting for right', expected_branch_id: 'right' }]);
      loaded(failed.request_id, 'left', 6);
      await view.settle();
      await sendText('stay on right');
      expect(chats()).toHaveLength(1);
    } finally { view.unmount(); }
  });

  it('replaces a silent read and waits for its matching branch', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval', 'Date'] });
    const { view, sendText, chats, emit, messages } = interactive('quiet', { loaded: false });
    try {
      await sendText('pending');
      vi.advanceTimersByTime(60_001);
      const reads = messages('load_session');
      expect(reads).toHaveLength(2);
      expect(reads[1]!.request_id).not.toBe(reads[0]!.request_id);
      expect(chats()).toHaveLength(0);
      emit({ type: 'session_loaded', data: {
        id: 'quiet', messages: [], request_id: reads[1]!.request_id, active_branch_id: 'current', run_active: false,
      } });
      await view.settle();
      expect(chats()).toMatchObject([{ text: 'pending', expected_branch_id: 'current' }]);
    } finally { view.unmount(); vi.useRealTimers(); }
  });
});

describe('asynchronous command rendering', () => {
  async function delayedCommand() {
    const { loadBackendCommands } = await import('../../src/commands/registry.js');
    let finish!: (response: Response) => void;
    const invoke = vi.fn(() => new Promise<Response>(resolve => { finish = resolve; }));
    vi.stubGlobal('fetch', vi.fn(async url => String(url).endsWith('/invoke')
      ? invoke() : Response.json({ commands: [{ name: 'delayed' }] })));
    await loadBackendCommands();
    const image = join(process.env.OPENPROGRAM_STATE_DIR!, 'artifact.png');
    writeFileSync(image, Buffer.from([1, 2, 3]));
    return { invoke, replyToCommand: (body: object) => finish(Response.json(body)), image };
  }

  it.each([false, true])('keeps an expanding command first with its files, queued=%s', async queued => {
    const { invoke, replyToCommand, image } = await delayedCommand();
    const { view, sendText, chats, ack, reply } = interactive();
    try {
      if (queued) {
        await sendText('first');
        ack(chats()[0]!.client_request_id, 'first');
      }
      await view.type('/delayed review ');
      await view.type(KEYS.paste(image));
      await view.type(KEYS.enter);
      await sendText('second');
      if (queued) reply({ type: 'result', msg_id: 'user-first', content: 'done' });
      await view.settle();
      expect(invoke).toHaveBeenCalledOnce();
      const offset = queued ? 1 : 0;
      expect(chats()).toHaveLength(offset);
      replyToCommand({ ok: true, kind: 'prompt', rendered: 'expanded review' });
      await view.settle();
      const command = chats()[offset]!;
      expect(command.text).toContain('expanded review');
      expect(command.attachments).toMatchObject([{ filename: 'artifact.png', data: 'AQID' }]);
      ack(command.client_request_id, 'command');
      reply({ type: 'result', msg_id: 'user-command', content: 'done' });
      await view.settle();
      expect(chats()[offset + 1]!.text).toBe('second');
      expect(invoke).toHaveBeenCalledOnce();
    } finally { view.unmount(); }
  });

  it('keeps the failed command and its file for explicit editing without looping', async () => {
    const { invoke, replyToCommand, image } = await delayedCommand();
    const { view, chats } = interactive();
    try {
      await view.type('/delayed review ');
      await view.type(KEYS.paste(image));
      await view.type(KEYS.enter);
      replyToCommand({ ok: false, error: 'offline' });
      await view.settle();
      expect(chats()).toHaveLength(0);
      expect(invoke).toHaveBeenCalledOnce();
      await view.type(KEYS.up);
      await view.type('e');
      await view.type(' revised');
      await view.type(KEYS.enter);
      expect(invoke).toHaveBeenCalledTimes(2);
      replyToCommand({ ok: true, kind: 'local' });
      await view.settle();
      expect(chats()[0]).toMatchObject({
        text: expect.stringMatching(/^\/delayed review .* revised$/),
        attachments: [{ filename: 'artifact.png', data: 'AQID' }],
      });
    } finally { view.unmount(); }
  });

  it('does not re-expand an unchanged unconfirmed command or give it a new request id', async () => {
    const { invoke, replyToCommand, image } = await delayedCommand();
    const { view, emit, chats } = interactive();
    try {
      await view.type('/delayed review ');
      await view.type(KEYS.paste(image));
      await view.type(KEYS.enter);
      replyToCommand({ ok: true, kind: 'prompt', rendered: 'rendered exactly once' });
      await view.settle();
      expect(chats()).toHaveLength(1);
      emit({ type: 'operation_error', data: {
        action: 'chat', session_id: 'selected', request_id: chats()[0]!.request_id, code: 'handler_error',
      } });
      await view.settle();
      expect(screen(view)).toContain('Delivery unconfirmed · /delayed review');
      // The turn may be running after all: the conversation is read first.
      emit({ type: 'session_loaded', data: { id: 'selected', active_branch_id: null, messages: [], run_active: false, run_seq: 1 } });
      await view.settle();
      await view.type(KEYS.up);
      await view.type('e');
      await view.type(KEYS.enter);
      expect(invoke).toHaveBeenCalledOnce();
      expect(chats()).toHaveLength(2);
      expectRepeat(chats()[1], chats()[0]);
    } finally { view.unmount(); }
  });

  it('ignores an expansion if its row was taken back for editing', async () => {
    const { replyToCommand } = await delayedCommand();
    const { view, sendText, chats } = interactive();
    try {
      await sendText('/delayed edit me');
      await view.type(KEYS.up);
      await view.type('e');
      replyToCommand({ ok: true, kind: 'prompt', rendered: 'obsolete' });
      await view.settle();
      expect(chats()).toHaveLength(0);
    } finally { view.unmount(); }
  });

  it.each(['known', 'resolving', 'unassigned', 'during checkout', 'lost receipt'])(
    'keeps a delayed command on the original branch, %s', async mode => {
    const { loadBackendCommands } = await import('../../src/commands/registry.js');
    let finish!: (response: Response) => void;
    vi.stubGlobal('fetch', vi.fn(async url => String(url).endsWith('/invoke')
      ? new Promise<Response>(resolve => { finish = resolve; })
      : Response.json({ commands: [{ name: 'privatecmd' }] })));
    await loadBackendCommands();
    const { view, sendText, chats, emit, messages, connection } = interactive('selected', { loaded: false });
    const load = (branch: string, seq: number, request_id?: unknown) => emit({
      type: 'session_loaded', data: {
        id: 'selected', messages: [], active_branch_id: branch, run_seq: seq, request_id, run_active: false,
      },
    });
    try {
      if (mode === 'known') load('a', 1);
      await view.settle();
      await sendText('/privatecmd abc');
      expect(finish).toBeTypeOf('function');
      if (mode === 'resolving') {
        load('a', 1);
        await view.settle();
      }
      await sendText('/branches checkout b');
      expect(messages('checkout_branch')).toHaveLength(1);
      const rendered = Response.json({ ok: true, kind: 'prompt', rendered: 'A private contents' });
      if (mode === 'during checkout') {
        finish(rendered);
        await view.settle();
        expect(chats()).toHaveLength(0);
      }
      if (mode === 'lost receipt') {
        connection('disconnected');
        await view.settle();
        connection('connected');
      } else {
        emit({ type: 'branch_checked_out', data: { action: 'checkout_branch', session_id: 'selected', ok: true, active_branch_id: 'b', head_msg_id: 'b', request_id: messages('checkout_branch')[0]!.request_id } });
      }
      await view.settle();
      load('b', 2, messages('load_session').at(-1)!.request_id);
      await view.settle();
      expect(chats()).toHaveLength(0);
      if (mode !== 'during checkout') finish(rendered);
      await view.settle();
      expect(chats()).toHaveLength(0);
      if (mode === 'unassigned' || mode === 'during checkout' || mode === 'lost receipt') {
        // The original branch was never identified. Require an explicit edit.
        await view.type(KEYS.up);
        await view.type('e');
        expect(chats()).toHaveLength(0);
        await view.type(' revised');
        await view.type(KEYS.enter);
        expect(chats().map(f => f.text)).toEqual(['A private contents revised']);
        return;
      }
      load('a', 3);
      await view.settle();
      expect(chats().map(f => f.text)).toEqual(['A private contents']);
    } finally { view.unmount(); }
  });
});

describe('first explicit checkout', () => {
  it.each(['b', null])('keeps input for manual recovery if the switch receipt was lost (%s)', async branch => {
    const { view, sendText, chats, emit, connection, messages } = interactive('unread', { loaded: false });
    try {
      await sendText('/branches checkout b');
      expect(messages('checkout_branch')).toHaveLength(1);
      await sendText('before confirmation');
      expect(chats()).toHaveLength(0);
      connection('disconnected');
      await view.settle();
      connection('connected');
      await view.settle();
      emit({ type: 'session_loaded', data: {
        id: 'unread', messages: [], active_branch_id: branch, run_seq: 3, run_active: false,
      } });
      await view.settle();
      expect(chats()).toHaveLength(0);
      await view.type(KEYS.up);
      await view.type('e');
      await view.type(' revised');
      await view.type(KEYS.enter);
      expect(chats().map(f => f.text)).toEqual(['before confirmation revised']);
    } finally { view.unmount(); }
  });

  it.each([false, true])('holds the provisional input for manual recovery, attached=%s', async attach => {
    const { view, sendText, chats, messages, emit, reply, ack } = interactive('no-first-read', { loaded: false });
    try {
      await sendText('/branches checkout b');
      await view.type('first part');
      if (attach) {
        const image = join(process.env.OPENPROGRAM_STATE_DIR!, 'pending.png');
        writeFileSync(image, Buffer.from([1, 2, 3]));
        await view.type(KEYS.paste(image));
      }
      emit({ type: 'branch_checked_out', data: { action: 'checkout_branch', session_id: 'no-first-read', ok: true, active_branch_id: 'b', head_msg_id: 'b', request_id: messages('checkout_branch')[0]!.request_id } });
      await view.settle();
      emit({ type: 'session_loaded', data: {
        id: 'no-first-read', messages: [], active_branch_id: 'b', run_seq: 1, run_active: false,
        request_id: messages('load_session').at(-1)!.request_id,
      } });
      await view.settle();
      await sendText('second');
      expect(chats().map(f => f.text)).toEqual(['second']);
      expect(chats()[0]!.attachments).toBeUndefined();
      ack(chats()[0]!.client_request_id, 'b');
      reply({ type: 'result', msg_id: 'user-b', content: 'done' });
      await view.settle();
      expect(chats()).toHaveLength(1);
      await view.type(KEYS.up);
      await view.type('e');
      await view.type(' revised');
      await view.type(KEYS.enter);
      expect(chats()[1]!.text).toMatch(/^first part.* revised$/);
      expect(chats()[1]!.attachments ?? []).toHaveLength(attach ? 1 : 0);
    } finally { view.unmount(); }
  });
});

describe('interactive Goal commands', () => {
  it('expires unanswered controls independently of the active request and drops late replies', () => {
    vi.useFakeTimers();
    try {
      const turn = new TurnLifecycle();
      const current = { sessionId: 'selected', requestId: 'foreground' };
      turn.begin(current);
      const report = vi.fn();
      const send = vi.fn((_id: string) => true);
      turn.submitControl(current.sessionId, send, report);
      const id = send.mock.calls[0]![0];
      vi.advanceTimersByTime(19_999);
      expect(report).not.toHaveBeenCalled();
      vi.advanceTimersByTime(1);
      expect(report).toHaveBeenCalledWith('Goal command unconfirmed. Check /goal status.');
      expect(turn.controlReply(id, current.sessionId, 'late', report)).toBe(true);
      expect(report).toHaveBeenCalledTimes(1);
      turn.submitControl(current.sessionId, () => false, report);
      expect(report).toHaveBeenLastCalledWith('Goal command not sent. Check the connection.');
      expect(vi.getTimerCount()).toBe(0);
      expect(turn.pending).toEqual(current);
    } finally { vi.useRealTimers(); }
  });

  it('shows the Worker response for a missing Goal without creating a turn or issuing REST mutations', async () => {
    const { view, sendText, chats, reply } = interactive();
    try {
      await sendText('/goal status');
      expect(chats()).toHaveLength(1);
      const status = chats()[0]!;
      expect(status).toMatchObject({ session_id: 'selected', text: '/goal status', request_id: status.client_request_id });
      expect(status.client_request_id).toBeTruthy();
      reply({ type: 'local_command', command: 'goal', client_request_id: status.client_request_id, content: 'No goal set.' });
      await view.settle();
      expect(output(view)).toContain('No goal set.');
      await sendText('/goal budget tokens=0 elapsed=12.5 cost=1.25');
      expect(chats().at(-1)?.text).toBe('/goal budget tokens=0 elapsed=12.5 cost=1.25');
      expect(vi.mocked(fetch).mock.calls.some(([url, init]) => String(url).endsWith('/goal') && init?.method === 'POST')).toBe(false);
      await sendText('next ordinary turn');
      expect(chats().at(-1)?.text).toBe('next ordinary turn');
    } finally { view.unmount(); }
  });

  it('routes controls immediately without ending a running turn or stealing Stop from it', async () => {
    const { view, sendText, chats, ack, reply, messages, emit } = interactive();
    try {
      await sendText('original');
      ack(chats()[0]!.client_request_id, 'running', 8);
      await sendText('queued user message');
      await sendText('/goal help');
      await sendText('/goal pause');
      await sendText('/goal cancel');
      expect(chats().map(f => f.text)).toEqual(['original', '/goal help', '/goal pause', '/goal cancel']);
      const [help, pause, cancel] = chats().slice(1).map(f => f.client_request_id);
      expect(new Set([help, pause, cancel]).size).toBe(3);
      reply({ type: 'local_command', command: 'goal', client_request_id: help, content: 'Goal help from Worker' });
      reply({ type: 'error', client_request_id: pause, content: 'Goal pause refused' });
      emit({ type: 'operation_error', data: {
        action: 'chat', session_id: 'selected', request_id: cancel, code: 'handler_error', message: 'Action failed',
      } });
      await view.settle();
      const text = output(view);
      expect(text).toContain('Goal help from Worker');
      expect(text).toContain('Goal pause refused');
      expect(text).toContain('Goal command unconfirmed. Check /goal status.');
      await view.type(KEYS.escape);
      await view.settle();
      expect(messages('execution.cancel')).toMatchObject([{ execution_id: 'running', expected_version: 8 }]);
      expect(chats()).toHaveLength(4);
      emit({ type: 'running_task_clear', data: { session_id: 'selected', execution_id: 'running', run_seq: 10 } });
      await view.settle();
      expect(chats().at(-1)?.text).toBe('queued user message');
    } finally { view.unmount(); }
  });

  it('never turns a typo, a missing argument or an extra control argument into an objective', async () => {
    const { view, sendText, chats } = interactive();
    try {
      for (const text of ['sttaus', 'cancle', 'resuem', 'budegt tokens=1', 'set', '--set', 'persistent',
        'status extra', 'cancel now', 'resume now', 'help extra', 'edit', 'budget', 'deadline']) {
        await sendText('/goal ' + text);
      }
      await sendText('  /GOAL cancle  ');
      expect(chats()).toEqual([]);
      expect(vi.mocked(fetch).mock.calls.some(([url, init]) => String(url).endsWith('/goal') && init?.method === 'POST')).toBe(false);
      expect(output(view)).toContain('Use /goal set');
    } finally { view.unmount(); }
  });

  it('starts a Goal on an empty draft through normal admission and keeps pre-ACK Stop on that send', async () => {
    const { view, sendText, chats, messages } = interactive(null);
    try {
      await sendText('/goal set cancel stale imports');
      expect(chats()).toHaveLength(1);
      const sent = chats()[0]!;
      expect(sent.text).toBe('/goal --set cancel stale imports');
      expect(sent.session_id).toMatch(/^local_/);
      expect(sent.client_request_id).toBeTruthy();
      expect(sent.request_id).not.toBe(sent.client_request_id);
      await view.type(KEYS.escape);
      await view.settle();
      expect(messages('execution.cancel')).toMatchObject([{
        session_id: sent.session_id, client_request_id: sent.client_request_id,
      }]);
    } finally { view.unmount(); }
  });

  it('holds resume behind the exact running turn, then admits it on the selected branch', async () => {
    const { view, sendText, chats, messages, emit, ack } = interactive();
    try {
      emit({ type: 'session_loaded', data: { id: 'selected', active_branch_id: 'left', messages: [], run_seq: 1 } });
      await view.settle();
      await sendText('original');
      ack(chats()[0]!.client_request_id, 'first');
      await sendText('/goal resume');
      expect(chats()).toHaveLength(1);
      emit({ type: 'running_task_clear', data: { session_id: 'selected', execution_id: 'first', run_seq: 2 } });
      await view.settle();
      expect(chats()).toHaveLength(2);
      const resume = chats()[1]!;
      expect(resume).toMatchObject({ text: '/goal resume', expected_branch_id: 'left' });
      ack(resume.client_request_id, 'resumed', 4);
      await view.type(KEYS.escape);
      await view.settle();
      expect(messages('execution.cancel')).toMatchObject([{ execution_id: 'resumed', expected_version: 4 }]);
    } finally { view.unmount(); }
  });

  it('does not apply a delayed control answer across checkout, disconnection or another session', async () => {
    const { view, sendText, chats, messages, emit, reply, connection } = interactive('goal-branch');
    try {
      const load = (active_branch_id: string, run_seq: number, request_id?: unknown) => emit({
        type: 'session_loaded', data: { id: 'goal-branch', active_branch_id, run_seq, request_id, messages: [] },
      });
      load('left', 1);
      await view.settle();
      await sendText('/goal status');
      expect(chats()[0]).toMatchObject({ text: '/goal status', expected_branch_id: 'left' });
      const old = chats()[0]!.client_request_id;
      await sendText('/branches checkout right');
      await sendText('/goal cancel');
      expect(chats()).toHaveLength(1);
      const checkout = messages('checkout_branch').at(-1)!;
      expect(checkout).toMatchObject({ session_id: 'goal-branch', head_msg_id: 'right', request_id: expect.any(String) });
      const reads = messages('load_session').length;
      emit({ type: 'branch_checked_out', data: { session_id: 'goal-branch', ok: true, active_branch_id: 'right' } });
      await view.settle();
      expect(messages('load_session')).toHaveLength(reads);
      emit({ type: 'branch_checked_out', data: { ...checkout, ok: true, active_branch_id: 'right' } });
      await view.settle();
      expect(messages('load_session')).toHaveLength(reads + 1);
      load('right', 2, messages('load_session').at(-1)?.request_id);
      await view.settle();
      reply({ type: 'local_command', command: 'goal', client_request_id: old, content: 'stale branch' });
      await sendText('/goal status');
      const next = chats().at(-1)!;
      expect(next.expected_branch_id).toBe('right');
      reply({ type: 'local_command', command: 'goal', session_id: 'foreign', client_request_id: next.client_request_id, content: 'foreign' });
      reply({ type: 'local_command', command: 'goal', branch_id: 'left', client_request_id: next.client_request_id, content: 'foreign branch' });
      reply({ type: 'local_command', command: 'goal', client_request_id: next.client_request_id, content: 'current goal' });
      await view.settle();
      expect(output(view)).toContain('current goal');
      expect(output(view)).not.toMatch(/stale branch|foreign/);
      await sendText('/goal budget tokens=0');
      const last = chats().at(-1)!;
      connection('disconnected');
      await sendText('/goal stop');
      connection('connected');
      load('right', 3);
      reply({ type: 'local_command', command: 'goal', client_request_id: last.client_request_id, content: 'stale transport' });
      await view.settle();
      expect(output(view)).not.toContain('stale transport');
      expect(chats().map(f => f.text)).toEqual(['/goal status', '/goal status', '/goal budget tokens=0']);
    } finally { view.unmount(); }
  });
});
