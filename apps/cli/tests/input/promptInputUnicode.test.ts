import React from 'react';
import { Stream } from 'stream';
import { describe, expect, it, vi } from 'vitest';

import {
  buildInputViewport,
  buildMultilineViewport,
  PromptInput,
} from '../../src/components/PromptInput/PromptInput.js';
import { defaultBindings } from '../../src/keybindings/resolve.js';
import { KeybindingsProvider } from '../../src/keybindings/KeybindingsContext.js';
import { renderSync } from '../../src/runtime/index';
import { stringWidth } from '../../src/runtime/ink/stringWidth.js';
import {
  nextGraphemeBoundary,
  previousGraphemeBoundary,
} from '../../src/runtime/utils/intl.js';

const stripAnsi = (s: string): string =>
  s.replace(/\x1b\[(\d*)C/g, (_m, n: string) => ' '.repeat(Number(n || '1'))).replace(/\x1b\[[0-9;?]*[A-Za-z]/g, '');

function renderPromptAt(node: React.ReactElement, cols: number, rows: number): string {
  const frames: string[] = [];
  const stdout = new Stream.Writable({
    write(chunk, _enc, cb) {
      frames.push(String(chunk));
      cb();
    },
  }) as unknown as NodeJS.WriteStream;
  stdout.columns = cols;
  stdout.rows = rows;
  stdout.isTTY = true;
  const stdin = new Stream.Readable({ read() {} }) as unknown as NodeJS.ReadStream & {
    setRawMode: (on: boolean) => void;
    ref: () => void;
    unref: () => void;
  };
  stdin.isTTY = true;
  stdin.setRawMode = () => {};
  stdin.ref = () => {};
  stdin.unref = () => {};
  stdin.setEncoding('utf8');
  const prevCols = process.stdout.columns;
  const prevRows = process.stdout.rows;
  process.stdout.columns = cols;
  process.stdout.rows = rows;
  const instance = renderSync(node, { stdout, stdin, exitOnCtrlC: false, patchConsole: false });
  try {
    return frames.filter((f) => stripAnsi(f).trim()).at(-1) ?? '';
  } finally {
    instance.unmount();
    instance.cleanup();
    process.stdout.columns = prevCols;
    process.stdout.rows = prevRows;
  }
}

describe('prompt Unicode editing', () => {
  const emoji = '👩‍💻';
  const combining = 'e\u0301';
  const value = `A${emoji}${combining}中`;
  const emojiStart = 1;
  const emojiEnd = emojiStart + emoji.length;
  const combiningEnd = emojiEnd + combining.length;

  it('moves by grapheme clusters instead of UTF-16 code units', () => {
    expect(nextGraphemeBoundary(value, emojiStart)).toBe(emojiEnd);
    expect(previousGraphemeBoundary(value, emojiEnd)).toBe(emojiStart);
    expect(nextGraphemeBoundary(value, emojiEnd)).toBe(combiningEnd);
    expect(previousGraphemeBoundary(value, combiningEnd)).toBe(emojiEnd);
  });

  it('renders the complete grapheme beneath the native IME cursor', () => {
    const emojiCursor = buildInputViewport(value, emojiStart, 40);
    expect(emojiCursor.cursor).toBe(emoji);
    expect(emojiCursor.after).toBe(`${combining}中`);

    const combiningCursor = buildInputViewport(value, emojiEnd, 40);
    expect(combiningCursor.cursor).toBe(combining);
    expect(combiningCursor.after).toBe('中');
  });

  it('tracks multiline cursor row/col and windows tall drafts', () => {
    const multi = 'first\n中A\nthird';
    // cursor at 'A' on line 1 (offset 1 inside line 1 -> index 6 + 1 = 7)
    const vp = buildMultilineViewport(multi, 7, 30, 5);
    expect(vp.aboveCount).toBe(0);
    expect(vp.belowCount).toBe(0);
    expect(vp.activeRowInView).toBe(1);
    expect(vp.activeViewport.before).toBe('中');
    expect(vp.activeViewport.cursor).toBe('A');

    const tall = Array.from({ length: 8 }, (_, i) => `L${i + 1}`).join('\n');
    const mid = buildMultilineViewport(tall, tall.indexOf('L5'), 30, 5);
    expect(mid.lines).toHaveLength(5);
    expect(mid.aboveCount).toBeGreaterThan(0);
    expect(mid.belowCount).toBeGreaterThan(0);
    expect(mid.lines[mid.activeRowInView]?.viewport.cursor).toBe('L');
  });

  it('never overflows narrow PromptInput with rightHint + vim or CJK slice straddle', () => {
    const vp = buildInputViewport('中文测试abc', 5, 4);
    const totalW =
      (vp.prefix ? 1 : 0) +
      stringWidth(vp.before) +
      stringWidth(vp.cursor) +
      stringWidth(vp.after) +
      (vp.suffix ? 1 : 0);
    expect(totalW).toBeLessThanOrEqual(4);

    const frame = renderPromptAt(
      React.createElement(
        KeybindingsProvider,
        { bindings: defaultBindings() },
        React.createElement(PromptInput, {
          busy: true,
          queued: [{ id: 'q1', text: 'next prompt' }],
          vim: true,
          onSubmit: vi.fn(),
          onStop: vi.fn(),
        }),
      ),
      38,
      12,
    );
    const out = stripAnsi(frame);
    for (const line of out.split('\n')) {
      expect(stringWidth(line.trimEnd())).toBeLessThanOrEqual(38);
    }
  });
});
