import React from 'react';
import { describe, expect, it } from 'vitest';
import { Messages } from '../../src/components/Messages.js';
import type { Turn } from '../../src/components/Turn.js';
import { renderWithUpdates } from '../renderToFrame';

/** Finished turns that count how often a render reads them. */
const finished = (count: number) => {
  let renders = 0;
  const turns = Array.from({ length: count }, (_, index) => {
    const turn = { id: `t${index}`, text: `line ${index}` } as Turn;
    Object.defineProperty(turn, 'role', {
      get: () => { renders += 1; return index % 2 ? 'assistant' : 'user'; },
    });
    return turn;
  });
  return { turns, take: () => { const seen = renders; renders = 0; return seen; } };
};

describe('an update of the streaming reply', () => {
  for (const count of [10, 100, 400]) {
    it(`renders none of ${count} finished turns`, () => {
      const { turns, take } = finished(count);
      const view = (text: string) => (
        <Messages committed={turns} streaming={{ id: 'reply', role: 'assistant', text, streaming: true }} />
      );
      const screen = renderWithUpdates(view('a'));
      expect(take()).toBeGreaterThanOrEqual(count);
      for (const text of ['one', 'two', 'LAST']) screen.rerender(view(text));
      expect(take()).toBe(0);
      expect(screen.lastFrame()).toContain('LAST');
      screen.unmount();
    });
  }
});
