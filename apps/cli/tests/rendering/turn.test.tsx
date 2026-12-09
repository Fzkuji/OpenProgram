import { beforeEach, describe, it, expect, vi } from 'vitest';
import React from 'react';
import { render, renderWithUpdates } from '../renderToFrame.js';
import { Messages } from '../../src/components/Messages.js';
import { TurnRow } from '../../src/components/Turn.js';
import { ToolExpansionContext } from '../../src/components/tools/ToolRow.js';

const { renderMarkdown } = vi.hoisted(() => ({
  renderMarkdown: vi.fn((text: string) => text),
}));

vi.mock('../../src/utils/markdown.js', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../src/utils/markdown.js')>();
  renderMarkdown.mockImplementation(actual.renderMarkdown);
  return {
    ...actual,
    renderMarkdown,
  };
});

const stripAnsi = (s: string): string => s.replace(/\x1b\[[0-9;?]*[A-Za-z]/g, '');

describe('TurnRow', () => {
  beforeEach(() => {
    renderMarkdown.mockClear();
  });

  it('user turn carries the > prefix on the first line', () => {
    const { lastFrame } = render(
      <TurnRow turn={{ id: 'u1', role: 'user', text: 'hello world' }} />,
    );
    const out = stripAnsi(lastFrame() ?? '');
    expect(out).toContain('> hello world');
  });

  it('assistant turn renders the bullet glyph', () => {
    const { lastFrame } = render(
      <TurnRow turn={{ id: 'a1', role: 'assistant', text: 'reply text' }} />,
    );
    const out = stripAnsi(lastFrame() ?? '');
    expect(out).toMatch(/●\s+reply text/);
  });

  it('renders tool calls under the assistant turn', () => {
    const { lastFrame } = render(
      <TurnRow
        turn={{
          id: 'a2',
          role: 'assistant',
          text: 'sure thing',
          tools: [
            { id: 't1', tool: 'Bash', input: 'ls /tmp', status: 'done' },
          ],
        }}
      />,
    );
    const out = stripAnsi(lastFrame() ?? '');
    expect(out).toContain('Bash');
    expect(out).toContain('ls /tmp');
  });

  it('system turn renders dim italic', () => {
    const { lastFrame } = render(
      <TurnRow turn={{ id: 's1', role: 'system', text: 'note' }} />,
    );
    const out = stripAnsi(lastFrame() ?? '');
    expect(out).toContain('note');
  });

  it('reuses committed markdown while only the streaming turn changes', () => {
    const committed = [
      { id: 'fixed', role: 'assistant' as const, text: '**fixed**' },
    ];
    const view = renderWithUpdates(
      <Messages
        committed={committed}
        streaming={{ id: 'live', role: 'assistant', text: 'one', streaming: true }}
      />,
    );

    try {
      expect(renderMarkdown).toHaveBeenCalledTimes(1);

      view.rerender(
        <Messages
          committed={committed}
          streaming={{ id: 'live', role: 'assistant', text: 'two', streaming: true }}
        />,
      );
      expect(renderMarkdown).toHaveBeenCalledTimes(1);
      const streamingFrame = stripAnsi(view.lastFrame() ?? '');
      expect(streamingFrame).toContain('two');
      expect(streamingFrame).not.toContain('one');

      view.rerender(
        <Messages
          committed={[{ ...committed[0], text: '**changed**' }]}
          streaming={{ id: 'live', role: 'assistant', text: 'two', streaming: true }}
        />,
      );
      expect(renderMarkdown).toHaveBeenCalledTimes(2);

      view.rerender(
        <Messages
          committed={[{ ...committed[0], text: '**changed**' }]}
          streaming={{ id: 'live', role: 'assistant', text: 'two', streaming: false }}
        />,
      );
      expect(renderMarkdown).toHaveBeenCalledTimes(3);
    } finally {
      view.unmount();
    }
  });

  it('re-renders committed markdown when the terminal width changes', async () => {
    const committed = [
      { id: 'fixed', role: 'assistant' as const, text: '---' },
    ];
    const view = renderWithUpdates(
      <Messages committed={committed} streaming={null} />,
    );

    try {
      expect(renderMarkdown).toHaveBeenCalledTimes(1);
      await view.resize(40);
      expect(renderMarkdown).toHaveBeenCalledTimes(2);
      const resizedMarkdown = renderMarkdown.mock.results.at(-1)?.value ?? '';
      expect(stripAnsi(resizedMarkdown)).toBe('─'.repeat(36));
    } finally {
      view.unmount();
    }
  });

  it('renders thinking blocks collapsed by default and expanded under ToolExpansionContext', () => {
    const turn = {
      id: 'a-think',
      role: 'assistant' as const,
      text: 'Done',
      blocks: [
        { kind: 'thinking' as const, text: 'Checking edge cases\nin detail', startedAt: 1000, endedAt: 4000 },
        { kind: 'text' as const, text: 'Done' },
      ],
    };
    const collapsed = stripAnsi(render(<TurnRow turn={turn} />).lastFrame() ?? '');
    expect(collapsed).toContain('∴ Thinking (3s)');
    expect(collapsed).not.toContain('Checking edge cases');

    const expanded = stripAnsi(
      render(
        <ToolExpansionContext.Provider value>
          <TurnRow turn={turn} />
        </ToolExpansionContext.Provider>,
      ).lastFrame() ?? '',
    );
    expect(expanded).toContain('∴ Thinking (3s)');
    expect(expanded).toContain('│ Checking edge cases');
    expect(expanded).toContain('│ in detail');
  });

  it('formats streaming markdown incrementally without invoking renderMarkdown', () => {
    const { lastFrame } = render(
      <TurnRow
        turn={{
          id: 'a-stream',
          role: 'assistant',
          text: '**bold**\n\n```ts\nconst x = 1;',
          streaming: true,
        }}
      />,
    );
    const out = stripAnsi(lastFrame() ?? '');
    expect(out).toContain('bold');
    expect(out).not.toContain('**bold**');
    expect(out).toContain('╭─ ts');
    expect(renderMarkdown).not.toHaveBeenCalled();
  });

  it('styles error system rows distinctly from multi-line info blocks', () => {
    const errOut = stripAnsi(
      render(<TurnRow turn={{ id: 's-err', role: 'system', text: 'error: connection lost' }} />).lastFrame() ?? '',
    );
    expect(errOut).toContain('│ error: connection lost');
  });

  it('groups consecutive done read/search tools when collapsed and expands them when expanded', () => {
    const turn = {
      id: 'a-explore',
      role: 'assistant' as const,
      text: 'Found it',
      blocks: [
        { kind: 'tool' as const, call: { id: 't1', tool: 'read', input: '{"file_path":"/a.ts"}', result: '1\tx', status: 'done' as const } },
        { kind: 'tool' as const, call: { id: 't2', tool: 'grep', input: '{"pattern":"foo"}', result: 'a.ts', status: 'done' as const } },
        { kind: 'text' as const, text: 'Found it' },
      ],
    };
    const collapsed = stripAnsi(render(<TurnRow turn={turn} />).lastFrame() ?? '');
    expect(collapsed).toContain('Explored 1 file, 1 search');
    expect(collapsed).not.toContain('/a.ts');

    const expanded = stripAnsi(
      render(
        <ToolExpansionContext.Provider value>
          <TurnRow turn={turn} />
        </ToolExpansionContext.Provider>,
      ).lastFrame() ?? '',
    );
    expect(expanded).toContain('read(/a.ts)');
    expect(expanded).toContain('grep("foo")');
    expect(expanded).not.toContain('Explored 1 file');
  });

  it('renders git diff system turns with file headers, line numbers, and fold hint', () => {
    const body = Array.from({ length: 40 }, (_, i) => `+added ${i + 1}`).join('\n');
    const diffText = [
      'diff --git a/src/app.ts b/src/app.ts',
      '--- a/src/app.ts',
      '+++ b/src/app.ts',
      '@@ -10,1 +10,41 @@',
      '-const x = 1;',
      '+const x = 2;',
      body,
    ].join('\n');

    const folded = stripAnsi(
      render(<TurnRow turn={{ id: 's-diff', role: 'system', text: diffText }} />).lastFrame() ?? '',
    );
    expect(folded).toContain('● src/app.ts +41 -1');
    expect(folded).toContain('10 - const x = 1;');
    expect(folded).toContain('10 + const x = 2;');
    expect(folded).toMatch(/… \+\d+ lines/);
  });
});
