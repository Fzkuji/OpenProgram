import React from 'react';
import { expect, it, vi } from 'vitest';
import { render, renderWithUpdates } from '../renderToFrame.js';
import {
  hydrateLoadedMessages,
  useWsEvents,
  type WsEventsCtx,
} from '../../src/screens/repl/useWsEvents.js';
import { TurnRow } from '../../src/components/Turn.js';
import type { ConnectionState } from '../../src/ws/client.js';
import { TurnLifecycle } from '../../src/screens/repl/turnLifecycle.js';

const stripAnsi = (s: string): string => s.replace(/\x1b\[[0-9;?]*[A-Za-z]/g, '');

vi.mock('../../src/utils/history.js', () => ({ trimHistoryFile: vi.fn() }));

it.each(['connecting', 'connected'] as const)('loads the selected session on %s startup and reconnection', async (initial) => {
  let changed: (state: ConnectionState) => void = () => {};
  const send = vi.fn();
  const ctx = {
    conversationId: 'saved-goal-session', setConnState: vi.fn(), pendingSendRef: { current: null },
    turn: new TurnLifecycle(), holdRef: { current: null }, setHold: vi.fn(),
    client: {
      getState: () => initial,
      send,
      on: () => () => {},
      onState: (fn: typeof changed) => { changed = fn; fn(initial); return () => {}; },
    },
  } as unknown as WsEventsCtx;
  function Probe() { useWsEvents(ctx); return null; }
  const view = renderWithUpdates(<Probe />);
  try {
    await vi.waitFor(() => expect(send).toHaveBeenCalledWith({ action: 'stats' }));
    if (initial === 'connecting') changed('connected');
    expect(send).toHaveBeenCalledWith({
      action: 'load_session', session_id: 'saved-goal-session', request_id: expect.any(String),
    });
    expect(send.mock.calls.filter(([request]) => request.action === 'load_session')).toHaveLength(1);
    send.mockClear();
    ctx.conversationId = 'newly-selected-session';
    changed('disconnected');
    expect(send).not.toHaveBeenCalled();
    changed('connected');
    expect(send).toHaveBeenCalledExactlyOnceWith({
      action: 'load_session', session_id: 'newly-selected-session', request_id: expect.any(String),
    });
  } finally { view.unmount(); }
});

it('hydrates stored thinking, tool, and text blocks on session_loaded while preserving plain turns', () => {
  const turns = hydrateLoadedMessages('s-rich', [
    { role: 'user', content: 'Inspect app.ts' },
    {
      role: 'assistant',
      content: '',
      blocks: [
        { type: 'thinking', text: 'Plan to read app.ts' },
        {
          type: 'tool',
          tool: 'read',
          tool_call_id: 'call_1',
          input: { file_path: '/src/app.ts' },
          result: '1\tconst a = 1;',
          is_error: false,
        },
        { type: 'text', text: 'All **good**.' },
      ],
    },
    { role: 'assistant', content: 'Legacy plain message' },
  ]);

  expect(turns).toHaveLength(3);
  expect(turns[1]?.blocks).toHaveLength(3);

  const rendered = stripAnsi(render(<TurnRow turn={turns[1]!} />).lastFrame() ?? '');
  expect(rendered).toContain('∴ Thinking');
  expect(rendered).toContain('read(/src/app.ts)');
  expect(rendered).toContain('Read 1 line');
  expect(rendered).toContain('All good.');

  const legacyOut = stripAnsi(render(<TurnRow turn={turns[2]!} />).lastFrame() ?? '');
  expect(legacyOut).toContain('Legacy plain message');
});
