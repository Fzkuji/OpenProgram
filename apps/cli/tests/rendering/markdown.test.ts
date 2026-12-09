import { afterAll, beforeAll, describe, expect, it } from 'vitest';
import React from 'react';
import { Stream } from 'stream';
import chalk from 'chalk';
import stripAnsi from 'strip-ansi';
import { Box, Text, renderSync } from '../../src/runtime/index';
import { stringWidth } from '../../src/runtime/ink/stringWidth.js';
import { getTheme } from '../../src/theme/themes.js';
import {
  renderMarkdown,
  renderStreamingMarkdown,
  splitStreamingMarkdown,
} from '../../src/utils/markdown.js';
import { highlightCodeLine } from '../../src/utils/syntax.js';

let prevLevel = chalk.level;
beforeAll(() => {
  prevLevel = chalk.level;
  chalk.level = 3;
});
afterAll(() => {
  chalk.level = prevLevel;
});

describe('syntax highlighting', () => {
  it('highlights keywords, strings, numbers, and comments without altering unknown langs', () => {
    const dark = getTheme('dark');
    const highlighted = highlightCodeLine('const x = "hi" + 42 // note', 'ts', dark);
    expect(stripAnsi(highlighted)).toBe('const x = "hi" + 42 // note');
    expect(highlighted).not.toBe('const x = "hi" + 42 // note');

    const plain = highlightCodeLine('hello world', 'unknownlang', dark);
    expect(plain).toBe('hello world');
  });
});

describe('renderMarkdown', () => {
  it('renders headings with underline on H1 and preserves ~100 without strikethrough', () => {
    const out = stripAnsi(renderMarkdown('# Title\n\nCosts ~100ms, not ~~old~~.', { width: 60 }));
    expect(out).toContain('Title');
    expect(out).toContain('───────');
    expect(out).toContain('~100ms');
    expect(out).toContain('old');
    // Only ~~old~~ gets SGR 9 (strikethrough)
    const raw = renderMarkdown('~100ms and ~~old~~', { width: 60 });
    expect(raw).toContain('~100ms');
    expect(raw).toMatch(/\x1b\[9m.*old/);
  });

  it('frames fenced code blocks with language badge and theme styling', () => {
    const raw = renderMarkdown('```ts\nconst n = 1;\n```', {
      width: 50,
      colors: getTheme('light'),
    });
    const out = stripAnsi(raw);
    expect(out).toContain('╭─ ts');
    expect(out).toContain('const n = 1;');
    expect(out).toContain('╰');
    expect(raw).not.toBe(out);
  });

  it('draws a Unicode box table on wide terminals and transposes cramped tables into cards', () => {
    const md = '| File | Status |\n| --- | --- |\n| app.ts | ok |\n| db.ts | fail |';

    const wide = stripAnsi(renderMarkdown(md, { width: 60 }));
    expect(wide).toContain('┌');
    expect(wide).toContain('│ File');
    expect(wide).toContain('└');

    const narrow = stripAnsi(renderMarkdown(md, { width: 16 }));
    expect(narrow).not.toContain('┌');
    expect(narrow).toContain('File: app.ts');
    expect(narrow).toContain('Status: ok');
    expect(narrow).toContain('File: db.ts');
  });

  it('handles CJK text width cleanly inside tables and paragraphs', () => {
    const md = '| 名称 | 状态 |\n| --- | --- |\n| 测试模块 | 完成 |';
    const out = stripAnsi(renderMarkdown(md, { width: 40 }));
    expect(out).toContain('┌');
    expect(out).toContain('名称');
    expect(out).toContain('测试模块');
  });

  it('rebalances wrapped truecolor inline code in tables and comments in code blocks', () => {
    const tableRaw = renderMarkdown(
      '| Symbol | Notes |\n| --- | --- |\n| `very_long_identifier_name_here` | ok |',
      { width: 42 },
    );
    const cellRow1 = tableRaw.split('\n').find((l) => l.includes('very_long_'));
    const cellRow2 = tableRaw.split('\n').find((l) => l.includes('er_name_here') || l.includes('ifier_name'));
    expect(cellRow1).toBeTruthy();
    expect(cellRow2).toBeTruthy();
    // Inline code bg must be closed before the vertical table separator.
    expect(cellRow1!).toMatch(/\x1b\[[^\n]*49m/);
    // Continuation line must reopen inlineCodeBg/inlineCodeFg (48;2;... / 38;2;...).
    expect(cellRow2!).toContain('\x1b[48;2;');

    const codeRaw = renderMarkdown('```ts\n// this is a very long syntax comment across wrap\n```', { width: 32 });
    const commentLine2 = codeRaw.split('\n').find((l) => l.includes('across'));
    expect(commentLine2).toContain('\x1b[38;2;');
  });

  it('never overflows narrow code blocks, long langs, wrapped H1s, aligned tables, or quoted code', () => {
    const narrowCode = stripAnsi(
      renderMarkdown('```typescript-extra-long-language-tag-title\nconst alphaBetaGammaDelta = 123;\n```', { width: 24 }),
    );
    for (const line of narrowCode.split('\n')) {
      expect(stringWidth(line)).toBeLessThanOrEqual(24);
    }

    const h1 = stripAnsi(renderMarkdown('# A Very Long Top Heading That Must Wrap Cleanly', { width: 24 }));
    for (const line of h1.split('\n')) {
      expect(stringWidth(line)).toBeLessThanOrEqual(24);
    }

    const headerOnly = stripAnsi(renderMarkdown('| ColAlpha | ColBeta |\n| --- | --- |', { width: 16 }));
    expect(headerOnly).toContain('ColAlpha');
    expect(headerOnly).toContain('ColBeta');

    const rightAlign = stripAnsi(renderMarkdown('| Name | Count |\n| :--- | ---: |\n| a | 7 |', { width: 50 }));
    expect(rightAlign).toMatch(/│\s{4,}7 │/);

    const quotedCode = renderMarkdown('> ```ts\n> const k = 1;\n> ```', { width: 40 });
    const innerCodeLine = quotedCode.split('\n').find((l) => l.includes('const'));
    expect(innerCodeLine).toBeTruthy();
    expect(innerCodeLine!).not.toContain('\x1b[3m');

    const quotedProse = renderMarkdown('> Quote with `inline_code` inside prose.', { width: 40 });
    expect(quotedProse).not.toContain('23;3m');
    expect(quotedProse).toContain('\x1b[3m');

    const tabbedCode = stripAnsi(
      renderMarkdown('```go\nfunc main() {\n\tfmt.Println("hello world")\n}\n```', { width: 40 }),
    );
    const tabLines = tabbedCode.split('\n');
    expect(tabLines[0]).toMatch(/^╭─ go/);
    for (const line of tabLines) {
      expect(stringWidth(line)).toBeLessThanOrEqual(40);
      if (line.startsWith('│')) expect(line.endsWith('│')).toBe(true);
    }

    // Live Ink cell-grid render must preserve both borders and never leak ANSI digits on wrapped inline code
    const renderedTable = renderMarkdown(
      '| Symbol | Notes |\n| --- | --- |\n| `very_long_identifier_name_here` | ok |',
      { width: 40 },
    );
    const frames: string[] = [];
    const stdout = new Stream.Writable({
      write(chunk, _enc, cb) {
        frames.push(String(chunk));
        cb();
      },
    }) as unknown as NodeJS.WriteStream;
    stdout.columns = 50;
    stdout.rows = 20;
    stdout.isTTY = true;
    const inst = renderSync(
      React.createElement(Box, { flexDirection: 'column', width: 40 }, React.createElement(Text, null, renderedTable)),
      {
        stdout,
        stdin: new Stream.Readable({ read() {} }) as unknown as NodeJS.ReadStream,
        exitOnCtrlC: false,
        patchConsole: false,
      },
    );
    try {
      const inkOut = stripAnsi(frames.join('\n')).replace(/\r/g, '\n');
      expect(inkOut).not.toContain('2;240;178');
      const wrappedSecondRow = inkOut.split('\n').find((l) => l.includes('fier_name') || l.includes('name_here'));
      expect(wrappedSecondRow).toBeTruthy();
      expect(wrappedSecondRow!.trimEnd().endsWith('│')).toBe(true);
    } finally {
      inst.unmount();
      inst.cleanup();
    }
  });
});

describe('streaming markdown', () => {
  it('splits at top-level blank lines outside open code fences', () => {
    const open = 'Intro paragraph\n\n```ts\nconst a = 1;\n\nconst b = 2;';
    const splitOpen = splitStreamingMarkdown(open);
    expect(splitOpen.stable).toBe('Intro paragraph');
    expect(splitOpen.tail).toContain('const a = 1;');
    expect(splitOpen.tail).toContain('const b = 2;');

    const closed = 'First\n\nSecond\n\nThird';
    const splitClosed = splitStreamingMarkdown(closed);
    expect(splitClosed.stable).toBe('First\n\nSecond');
    expect(splitClosed.tail).toBe('Third');
  });

  it('suppresses partial closing fences and incomplete trailing table rows', () => {
    const partialFence = renderStreamingMarkdown('```ts\nconst x = 1;\n``', { width: 40 });
    const plain = stripAnsi(partialFence);
    expect(plain).toContain('╭─ ts');
    expect(plain).toContain('const x = 1;');
    expect(plain).not.toContain('``');
    expect(plain).not.toContain('╰');

    const partialTable = stripAnsi(
      renderStreamingMarkdown('| A | B |\n| - | - |\n| 1 | 2 |\n| 3', { width: 40 }),
    );
    expect(partialTable).toContain('│ 1');
    expect(partialTable).not.toContain('│ 3');
  });
});
