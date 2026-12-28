/** The permission mode of the branch shown, on the production REPL with an in-memory Worker. */
import { describe, expect, it, vi } from 'vitest';
import { KEYS } from '../keyHarness.js';
import { interactive, output, temporaryState } from './interactiveClient.js';

temporaryState();

describe('permission mode of the branch shown', () => {
  it('keeps the permission chosen for a new conversation when its first message is refused', async () => {
    const { view, chats, sendText, emit } = interactive(null);
    try {
      await view.type('\x1b[Z');
      await sendText('plan this');
      const first = chats()[0]!;
      emit({ type: 'action_error', data: { action: 'chat', code: 'worker_stopping',
        session_id: first.session_id, request_id: first.request_id, client_request_id: first.client_request_id } });
      await view.settle();
      expect(output(view)).toContain('> plan this');
      await view.type(KEYS.enter);
      expect(chats()).toHaveLength(2);
      expect(chats()[1]).toMatchObject({ text: 'plan this', permission_mode: 'auto', session_id: first.session_id });
      expect(chats()[1]!.client_request_id).not.toBe(first.client_request_id);
    } finally { view.unmount(); }
  });

  it('shows Bypass for a new conversation until the Worker names the default mode, and a picked mode stays', async () => {
    const { view, messages, chats, sendText, emit } = interactive(null);
    const answer = (mode: string) => emit({ type: 'permission_changed', data: {
      ...messages('set_permission').at(-1), error: 'invalid_session', default_mode: mode,
    } });
    try {
      expect(output(view)).toContain('bypass');
      expect(messages('set_permission')).toMatchObject([{ session_id: '' }]);
      answer('ask');
      await view.settle();
      expect(output(view)).toContain('manual');
      await view.type('\x1b[Z');
      answer('bypass');
      await sendText('explicit draft mode');
      expect(chats()).toMatchObject([{ permission_mode: 'plan' }]);
    } finally { view.unmount(); }
  });

  it('goes on to the mode asked for last when the key is pressed again before the answer', async () => {
    const { view, messages, emit } = interactive('quick-permission', { loaded: false });
    const writes = () => messages('set_permission').filter(frame => frame.mode);
    const confirm = (version: number) => emit({ type: 'permission_changed', data: {
      ...writes().at(-1), branch_id: 'a', active_branch_id: 'a', version,
    } });
    try {
      emit({ type: 'session_loaded', data: { id: 'quick-permission', active_branch_id: 'a', messages: [], run_active: false,
        settings: { permission_mode: 'bypass', permission_version: 4 } } });
      await view.settle();
      await view.type('\x1b[Z\x1b[Z\x1b[Z');
      expect(writes()).toMatchObject([{ mode: 'auto', expected_version: 4 }]);
      confirm(5);
      await view.settle();
      expect(writes().slice(1)).toMatchObject([{ mode: 'plan', expected_version: 5, branch_id: 'a' }]);
      confirm(6);
      await view.settle();
      expect(writes()).toHaveLength(2);
    } finally { view.unmount(); }
  });

  it('says at once that a permission change is not authorized, and only for its own request', async () => {
    const { view, messages, emit } = interactive('denied-permission', { loaded: false });
    const write = () => messages('set_permission').filter(frame => frame.mode).at(-1)!;
    const denied = (request_id: unknown) => emit({ type: 'error', error: 'forbidden', action: 'set_permission',
      session_id: 'denied-permission', request_id, detail: 'missing scope sessions:write' });
    try {
      emit({ type: 'session_loaded', data: { id: 'denied-permission', active_branch_id: 'a', messages: [], run_active: false,
        settings: { permission_mode: 'bypass', permission_version: 4 } } });
      await view.settle();
      await view.type('\x1b[Z');
      denied('another');
      await view.settle();
      expect(output(view)).not.toContain('refused');
      denied(write().request_id);
      await view.settle();
      expect(output(view)).toContain('Permission update refused: this client is not authorized to change it.');
      expect(output(view)).not.toContain('missing scope');
      await view.type('\x1b[Z');
      expect(messages('set_permission').filter(frame => frame.mode)).toHaveLength(2);
    } finally { view.unmount(); }
  });

  it('accepts the next /permissions choice immediately after a matching refusal', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'], shouldAdvanceTime: true });
    const { view, messages, emit, sendText } = interactive('s', { loaded: false });
    const writes = () => messages('set_permission').filter(frame => frame.mode);
    try {
      emit({ type: 'session_loaded', data: { id: 's', active_branch_id: 'a', messages: [], run_active: false,
        settings: { permission_mode: 'ask', permission_version: 1 } } });
      await view.settle();
      await sendText('/permissions plan');
      expect(writes()).toMatchObject([{ mode: 'plan', branch_id: 'a', expected_version: 1 }]);
      const data = { action: 'set_permission', session_id: 's', request_id: writes()[0]!.request_id,
        code: 'worker_stopping', message: 'private details' };
      const refused = (override = {}) => emit({ type: 'action_error', data: { ...data, ...override } });
      for (const other of [{ session_id: 'other' }, { request_id: 'older' }, { branch_id: 'b' }]) refused(other);
      await view.settle();
      const beforeRefusal = output(view);
      refused();
      refused();
      await view.settle();
      expect(writes()).toHaveLength(1);
      await sendText('/permissions auto');
      expect(writes().slice(1)).toMatchObject([{ mode: 'auto', branch_id: 'a', expected_version: 1 }]);
      expect(beforeRefusal).not.toMatch(/Permission update refused|action set_permission failed/);
      refused();
      emit({ type: 'permission_changed', data: { ...writes()[1], branch_id: 'a', version: 2 } });
      vi.advanceTimersByTime(4100);
      await view.settle();
      expect(output(view)).toContain('Permission update refused');
      expect(output(view)).not.toMatch(/private details|action set_permission failed|not confirmed/);
      await view.type('\x1b[Z');
      expect(writes()[2]).toMatchObject({ mode: 'ask', expected_version: 2 });
    } finally { view.unmount(); vi.useRealTimers(); }
  });

  it('reads back an uncertain permission write once without resending it or touching the input', async () => {
    const { view, messages, emit, chats } = interactive('uncertain', { loaded: false });
    const actions = () => messages('set_permission');
    try {
      emit({ type: 'session_loaded', data: { id: 'uncertain', active_branch_id: 'a', messages: [], run_active: false,
        settings: { permission_mode: 'ask', permission_version: 9 } } });
      await view.settle();
      await view.type('keep this draft');
      await view.type('\x1b[Z');
      const write = actions().at(-1)!;
      expect(write).toMatchObject({ mode: 'plan', expected_version: 9 });
      const error = (request_id: unknown) => emit({ type: 'operation_error', data: {
        action: 'set_permission', session_id: 'uncertain', branch_id: 'a', request_id, code: 'handler_error',
      } });
      await view.type('\x1b[Z'); // a newer choice was waiting for this write to succeed
      const offset = actions().length;
      error(write.request_id);
      error(write.request_id);
      expect(actions().slice(offset)).toMatchObject([{ session_id: 'uncertain', branch_id: 'a' }]);
      const read = actions().at(-1)!;
      expect(read).not.toHaveProperty('mode');
      emit({ type: 'permission_changed', data: { ...read, mode: 'plan', version: 10 } });
      await view.settle();
      expect(actions()).toHaveLength(offset + 1);
      await view.type('\x1b[Z');
      expect(actions().at(-1)).toMatchObject({ mode: 'bypass', expected_version: 10 });
      await view.type(KEYS.enter);
      expect(chats()).toMatchObject([{ text: 'keep this draft' }]);
    } finally { view.unmount(); }
  });

  it('keeps the chosen draft permission when assigning the first conversation id', async () => {
    const { view, chats, sendText } = interactive(null);
    try {
      await view.type('\x1b[Z');
      await sendText('explicit draft mode');
      expect(chats()).toMatchObject([{ permission_mode: 'auto', expected_branch_id: null }]);
    } finally { view.unmount(); }
  });

  it('keeps the branch version but retires permission replies across A to B to A', async () => {
    const { view, messages, emit } = interactive('permission-aba', { loaded: false });
    const load = async (branch: string, mode: string, version: number, sequence: number) => {
      emit({ type: 'session_loaded', data: {
        id: 'permission-aba', active_branch_id: branch, messages: [], run_active: false, run_seq: sequence,
        settings: { permission_mode: mode, permission_version: version },
      } });
      await view.settle();
    };
    try {
      await load('a', 'ask', 9, 1);
      await view.type('\x1b[Z');
      const old = messages('set_permission').at(-1)!;
      await load('b', 'bypass', 1, 2);
      await load('a', 'auto', 8, 3);
      emit({ type: 'permission_changed', data: {
        ...old, branch_id: 'a', active_branch_id: 'a', mode: 'plan', version: 10,
      } });
      await view.settle();
      await view.type('\x1b[Z');
      const next = messages('set_permission').at(-1)!;
      expect(next.request_id).not.toBe(old.request_id);
      expect(next).toMatchObject({ mode: 'plan', expected_version: 9, branch_id: 'a' });
    } finally { view.unmount(); }
  });

  it('reads the mode again when a write is answered after its wait ended', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'], shouldAdvanceTime: true });
    const { view, messages, emit } = interactive('late-permission', { loaded: false });
    const answer = (frame: Record<string, unknown>) => emit({ type: 'permission_changed', data: {
      ...frame, branch_id: 'a', active_branch_id: 'a', mode: 'auto', version: 5,
    } });
    try {
      emit({ type: 'session_loaded', data: { id: 'late-permission', active_branch_id: 'a', messages: [], run_active: false,
        settings: { permission_mode: 'bypass', permission_version: 4 } } });
      await view.settle();
      await view.type('\x1b[Z');
      const write = messages('set_permission').at(-1)!;
      vi.advanceTimersByTime(4100);
      await view.settle();
      expect(output(view)).toContain('Permission update was not confirmed.');
      const before = messages('set_permission').length;
      // The answer and the broadcast of the same change.
      answer(write);
      const read = messages('set_permission').at(-1)!;
      expect(messages('set_permission')).toHaveLength(before + 1);
      expect(read).toMatchObject({ session_id: 'late-permission', branch_id: 'a' });
      expect(read).not.toHaveProperty('mode');
      answer(read);
      answer(write);
      expect(messages('set_permission')).toHaveLength(before + 1);
      await view.settle();
      await view.type('\x1b[Z');
      expect(messages('set_permission').at(-1)).toMatchObject({ mode: 'ask', expected_version: 5 });
    } finally { view.unmount(); vi.useRealTimers(); }
  });

  it.each([false, true])('uses the checked-out branch’s permission version, previous write pending=%s', async pending => {
    const { view, messages, sendText, emit } = interactive('branch-permissions', { loaded: false });
    const writes = () => messages('set_permission').filter(frame => frame.mode);
    const loaded = (branch: string, mode: string, version: number) => emit({
      type: 'session_loaded', data: {
        id: 'branch-permissions', request_id: messages('load_session').at(-1)!.request_id,
        active_branch_id: branch, messages: [], run_active: false,
        settings: { permission_mode: mode, permission_version: version },
      },
    });
    try {
      loaded('a', 'ask', 9);
      await view.settle();
      if (pending) await view.type('\x1b[Z');
      const previous = writes()[0];
      await sendText('/branch checkout b');
      const change = messages('checkout_branch').at(-1)!;
      emit({ type: 'branch_checked_out', data: { ...change, ok: true, active_branch_id: 'b' } });
      await view.settle();
      loaded('b', 'bypass', 1);
      if (previous) {
        for (const extra of [
          { request_id: previous.request_id, branch_id: 'a', mode: 'plan', version: 10 },
          { request_id: previous.request_id, error: 'session_not_found' },
          { request_id: 'another-pane', branch_id: 'a', mode: 'ask', version: 20 },
          { request_id: 'missing-branch', mode: 'ask', version: 40 },
          { request_id: 'older-b', branch_id: 'b', mode: 'plan', version: 0 },
        ]) emit({ type: 'permission_changed', data: {
          action: 'set_permission', session_id: 'branch-permissions', active_branch_id: 'b', ...extra,
        } });
      }
      await view.settle();
      await view.type('\x1b[Z');
      expect(writes()).toHaveLength(pending ? 2 : 1);
      expect(writes().at(-1)).toMatchObject({ mode: 'auto', expected_version: 1, branch_id: 'b' });
      if (previous) expect(previous).toMatchObject({ mode: 'plan', expected_version: 9, branch_id: 'a' });
    } finally { view.unmount(); }
  });

  it('blocks permission writes during checkout and accepts broadcasts only for the selected branch', async () => {
    const { view, messages, sendText, emit } = interactive('switching-permissions', { loaded: false });
    const writes = () => messages('set_permission').filter(frame => frame.mode);
    try {
      emit({ type: 'session_loaded', data: {
        id: 'switching-permissions', active_branch_id: 'a', messages: [], run_active: false,
        settings: { permission_mode: 'ask', permission_version: 9 },
      } });
      await view.settle();
      await sendText('/branch checkout b');
      await view.type('\x1b[Z');
      expect(writes()).toHaveLength(0);
      emit({ type: 'branch_checked_out', data: {
        ...messages('checkout_branch').at(-1), ok: true, active_branch_id: 'b',
      } });
      await view.settle();
      await view.type('\x1b[Z');
      expect(writes()).toHaveLength(0);
      emit({ type: 'session_loaded', data: {
        id: 'switching-permissions', active_branch_id: 'b', messages: [], run_active: false,
        settings: { permission_mode: 'bypass', permission_version: 1 },
      } });
      emit({ type: 'permission_changed', data: {
        session_id: 'switching-permissions', request_id: 'peer', branch_id: 'b', mode: 'auto', version: 2,
      } });
      await view.settle();
      await view.type('\x1b[Z');
      expect(writes()).toMatchObject([{ mode: 'ask', expected_version: 2, branch_id: 'b' }]);
    } finally { view.unmount(); }
  });

  it('only restores permission settings from an accepted read and a current version', async () => {
    const { view, messages, emit } = interactive('permissions', { loaded: false });
    try {
      const read = messages('load_session')[0]!;
      emit({ type: 'session_loaded', data: {
        id: 'permissions', request_id: read.request_id, active_branch_id: 'a', run_active: false, messages: [],
        settings: { permission_mode: 'ask', permission_version: 9 },
      } });
      emit({ type: 'session_loaded', data: {
        id: 'permissions', request_id: 'previous', active_branch_id: 'b', run_active: false, messages: [],
        permission_mode: 'bypass', permission_version: 100,
      } });
      emit({ type: 'session_loaded', data: {
        id: 'permissions', active_branch_id: 'a', run_active: false, messages: [],
        settings: { permission_mode: 'auto', permission_version: 8 },
      } });
      await view.settle();
      await view.type('\x1b[Z');
      expect(messages('set_permission').at(-1)).toMatchObject({ expected_version: 9, mode: 'plan' });
    } finally { view.unmount(); }
  });
});
