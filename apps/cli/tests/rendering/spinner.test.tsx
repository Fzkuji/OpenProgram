import React from 'react';
import { describe, expect, it } from 'vitest';
import stripAnsi from 'strip-ansi';
import { render } from '../renderToFrame.js';
import { shimmerTiers } from '../../src/components/ShimmerText.js';
import { Spinner } from '../../src/components/Spinner.js';

describe('shimmerTiers', () => {
  it('sweeps highlight and accent bands across the string', () => {
    const atStart = shimmerTiers(6, 2);
    expect(atStart[0]).toBe('highlight');
    expect(atStart[5]).toBe('base');

    const atMid = shimmerTiers(6, 5);
    expect(atMid[3]).toBe('highlight');
    expect(atMid[0]).toBe('base');
  });

  it('handles empty strings cleanly', () => {
    expect(shimmerTiers(0, 3)).toEqual([]);
  });
});

describe('Spinner', () => {
  it('renders CJK/ASCII verbs with elapsed seconds and detail', () => {
    const { lastFrame } = render(
      <Spinner verb="Thinking" elapsed={12} detail="42 chars/s" />,
    );
    const out = stripAnsi(lastFrame() ?? '');
    expect(out).toContain('Thinking');
    expect(out).toContain('(12s)');
    expect(out).toContain('42 chars/s');

    const cjk = stripAnsi(render(<Spinner verb="思考中" elapsed={3} />).lastFrame() ?? '');
    expect(cjk).toContain('思考中');
    expect(cjk).toContain('(3s)');
  });
});
