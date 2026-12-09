import React, { createRef } from 'react';
import { describe, expect, it } from 'vitest';
import { Box, Text, type ScrollBoxHandle } from '../../src/runtime/index.js';
import { TranscriptViewport } from '../../src/components/TranscriptViewport.js';
import { renderWithKeys } from '../keyHarness.js';

const stripAnsi = (s: string): string =>
  s
    .replace(/\x1b\[(\d*)C/g, (_m, n: string) => ' '.repeat(Number(n || '1')))
    .replace(/\x1b\[[0-9;?]*[A-Za-z]/g, '');

describe('TranscriptViewport', () => {
  it('hides scroll-to-latest pill when sticky at bottom and shows it when scrolled up', async () => {
    const scrollRef = createRef<ScrollBoxHandle | null>();
    const lines = Array.from({ length: 80 }, (_, i) => `line ${i + 1}`);
    const view = renderWithKeys(
      <Box height={20} width={80} flexDirection="column">
        <TranscriptViewport stickyBottom scrollRef={scrollRef}>
          {lines.map((line) => (
            <Text key={line}>{line}</Text>
          ))}
        </TranscriptViewport>
      </Box>,
    );

    try {
      await view.settle();
      const initialFrames = stripAnsi(view.frames.join('\n'));
      expect(initialFrames).not.toContain('End to jump');
      expect(scrollRef.current?.isSticky()).toBe(true);

      const beforeScrollMark = view.frames.length;
      scrollRef.current?.scrollTo(0);
      await view.settle();
      const afterScroll = stripAnsi(view.frames.slice(beforeScrollMark).join('\n'));
      expect(afterScroll).toContain('below · End to jump');
      expect(scrollRef.current?.isSticky()).toBe(false);

      const beforeBottomMark = view.frames.length;
      scrollRef.current?.scrollToBottom();
      await view.settle();
      const afterBottom = stripAnsi(view.frames.slice(beforeBottomMark).join('\n'));
      expect(afterBottom).not.toContain('End to jump');
      expect(scrollRef.current?.isSticky()).toBe(true);
    } finally {
      view.unmount();
    }
  });
});
