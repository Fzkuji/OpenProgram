/** REPL integration tests for dynamic /effort, /fast mode + BottomBar badge, and 0-arg /fork. */
import { describe, expect, it, vi } from 'vitest';
import { KEYS } from '../keyHarness.js';
import { workerRoutes } from '../workerRoutes.js';
import { interactive, output, screen, temporaryState } from './interactiveClient.js';

temporaryState();

describe('/effort, /fast, and /fork in REPL', () => {
  it('drives /effort picker from active model thinking options including max/ultra/persistent', async () => {
    workerRoutes({
      'GET /api/agent_settings': {
        chat: {
          provider: 'anthropic',
          model: 'claude-opus-4-6',
          thinking: {
            label: 'thinking',
            options: [
              { value: 'off', desc: 'No reasoning' },
              { value: 'high', desc: 'Deep reasoning' },
              { value: 'max', desc: 'Maximum effort' },
              { value: 'ultra', desc: 'Beyond maximum' },
              { value: 'persistent', desc: 'Keep working on long-running tasks' },
            ],
            default: 'high',
          },
          fast: true,
          fast_capability: { status: 'supported', source: 'configuration' },
        },
      },
    });
    const { view, sendText, chats, emit } = interactive('selected', { loaded: false });
    try {
      emit({
        type: 'session_loaded',
        data: {
          id: 'selected',
          active_branch_id: null,
          messages: [],
          run_active: false,
          run_seq: 0,
          settings: { thinking_effort: 'max', service_tier: '' },
          agent_settings: {
            chat: {
              provider: 'anthropic',
              model: 'claude-opus-4-6',
              thinking: {
                label: 'thinking',
                options: [
                  { value: 'off', desc: 'No reasoning' },
                  { value: 'high', desc: 'Deep reasoning' },
                  { value: 'max', desc: 'Maximum effort' },
                  { value: 'ultra', desc: 'Beyond maximum' },
                  { value: 'persistent', desc: 'Keep working on long-running tasks' },
                ],
                default: 'high',
              },
              fast: true,
              fast_capability: { status: 'supported', source: 'configuration' },
            },
          },
        },
      });
      await view.settle();
      expect(screen(view)).toContain('✦max');

      await sendText('/effort');
      await view.settle();
      const pickerText = screen(view);
      expect(pickerText).toContain('max');
      expect(pickerText).toContain('ultra');
      expect(pickerText).toContain('persistent');
      await view.type(KEYS.escape);
      await view.settle();

      await sendText('/effort persistent');
      await view.settle();
      expect(screen(view)).toContain('✦persistent');

      await sendText('hello world');
      await view.settle();
      expect(chats()[0]).toMatchObject({ text: 'hello world', thinking_effort: 'persistent' });
    } finally {
      view.unmount();
    }
  });

  it('toggles /fast mode, renders BottomBar badge, persists service_tier, and sends it on turns', async () => {
    const worker = workerRoutes({
      'POST /api/sessions/selected/branch_settings': { ok: true, settings: { service_tier: 'priority' } },
    });
    const { view, sendText, chats, emit } = interactive('selected', { loaded: false });
    try {
      emit({
        type: 'session_loaded',
        data: {
          id: 'selected',
          active_branch_id: null,
          messages: [],
          run_active: false,
          run_seq: 0,
          settings: { thinking_effort: 'high', service_tier: '' },
          agent_settings: {
            chat: {
              provider: 'xai',
              model: 'grok-4.6',
              fast: true,
              fast_capability: { status: 'supported', source: 'xai-api' },
            },
          },
        },
      });
      await view.settle();
      expect(screen(view)).not.toContain('⚡fast');

      await sendText('/fast on');
      await view.settle();
      expect(screen(view)).toContain('⚡fast');
      expect(output(view)).toContain('Fast mode enabled');

      await vi.waitFor(() => {
        expect(worker.of('POST /api/sessions/selected/branch_settings').map((r) => r.body)).toEqual([
          { service_tier: 'priority' },
        ]);
      });

      await sendText('run fast');
      await view.settle();
      expect(chats()[0]).toMatchObject({ text: 'run fast', service_tier: 'priority' });
    } finally {
      view.unmount();
    }
  });

  it('forks the active conversation on 0-arg /fork and switches to the forked session', async () => {
    const worker = workerRoutes({
      'POST /api/chat/branch_session': {
        ok: true,
        session_id: 'selected',
        msg_id: 'm1',
        new_session_id: 'local_forked_99',
        title: 'my-fork',
      },
    });
    const { view, sendText, messages } = interactive('selected');
    try {
      await sendText('/fork my-fork');
      await vi.waitFor(() => {
        expect(worker.of('POST /api/chat/branch_session').map((r) => r.body)).toEqual([
          { session_id: 'selected', title: 'my-fork' },
        ]);
        expect(messages('load_session').some((f) => f.session_id === 'local_forked_99')).toBe(true);
      });
      expect(output(view)).toContain('local_forked_99 (my-fork)');
    } finally {
      view.unmount();
    }
  });
});
