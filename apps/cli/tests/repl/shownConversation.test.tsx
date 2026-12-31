import React from 'react';
import { afterEach, expect, it } from 'vitest';

import { renderWithKeys } from '../keyHarness.js';
import { setTerminalFocused } from '../../src/runtime/ink/terminal-focus-state.js';
import { useShownConversation } from '../../src/screens/repl/useShownConversation.js';
import type { BackendClient } from '../../src/ws/client.js';

afterEach(() => setTerminalFocused(true));

it('tells the Worker which conversation is in front of the user', async () => {
  const sent: unknown[] = [];
  const client = {
    getState: () => 'connected', onState: () => () => {}, send: (frame: unknown) => { sent.push(frame); },
  } as unknown as BackendClient;
  const Shows = ({ id }: { id?: string }) => { useShownConversation(client, id); return null; };
  const settled = () => new Promise((resolve) => setTimeout(resolve, 30));

  const view = renderWithKeys(<Shows id="s1" />);
  await settled();
  expect(sent.splice(0)).toEqual([
    // A terminal that has not said that it reports its focus is not in front.
    { action: 'set_window_hidden', hidden: true }, { action: 'mark_session_read', session_id: 's1' },
  ]);
  setTerminalFocused(true);
  await settled();
  expect(sent.splice(0)[0]).toEqual({ action: 'set_window_hidden', hidden: false });
  view.rerender(<Shows />);
  await settled();
  expect(sent.at(-1)).toEqual({ action: 'mark_session_read' });
  view.unmount();
});
