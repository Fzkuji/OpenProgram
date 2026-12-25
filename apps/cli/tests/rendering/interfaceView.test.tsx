import React from 'react';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, describe, expect, it } from 'vitest';

import { personalMatcher } from '../../../web/lib/interface-view/personal-text.ts';
import { BottomBar } from '../../src/components/BottomBar.js';
import { ToolExpansionContext } from '../../src/components/tools/ToolRow.js';
import { groupPlainSteps, TurnRow, type ToolCall, type Turn, type TurnBlock } from '../../src/components/Turn.js';
import { coverText } from '../../src/runtime/ink/coverText.js';
import {
  cellAt, CellWidth, CharPool, createScreen, HyperlinkPool, setCellAt, StylePool, type Screen,
} from '../../src/runtime/ink/screen.js';
import { interfaceViewMayHaveChanged, SimpleViewContext, storedView, viewIn } from '../../src/utils/interfaceView.js';
import { setLanguage } from '../../src/i18n.js';
import { QuestionPicker } from '../../src/screens/repl/pickers/question.js';
import { Box, Text } from '../../src/runtime/index';
import { renderWithKeys } from '../keyHarness.js';
import { render } from '../renderToFrame.js';

const strip = (s: string): string =>
  s.replace(/\x1b\[(\d*)C/g, (_m, n: string) => ' '.repeat(Number(n || '1'))).replace(/\x1b\[[0-9;?]*[A-Za-z]/g, '');

const call = (id: string, tool: string, input: object, more: Partial<ToolCall> = {}): ToolCall =>
  ({ id, tool, input: JSON.stringify(input), state: 'done', result: 'ok', ...more });

const turn = (blocks: TurnBlock[]): Turn => ({ id: 't', role: 'assistant', text: '', blocks, footnote: 'answered by gpt-x' });

const drawn = (node: React.ReactElement): string => strip(render(node).lastFrame() ?? '');

describe('the simple view in the terminal', () => {
  const work: TurnBlock[] = [
    { kind: 'text', text: 'I will look.' },
    { kind: 'tool', call: call('1', 'bash', { command: 'rg -n "TODO" --glob "*.ts" | wc -l' }) },
    { kind: 'tool', call: call('2', 'Edit', { file_path: '/home/anna/letter.md', old_string: 'a', new_string: 'b' }) },
    { kind: 'tool', call: call('3', 'web_search', { query: 'opening hours' }, { state: 'failed', result: 'no answer' }) },
    { kind: 'text', text: 'Done.' },
  ];

  it('tells a run of steps in one sentence, without commands or line counts', () => {
    const out = drawn(<SimpleViewContext.Provider value><TurnRow turn={turn(work)} /></SimpleViewContext.Provider>);
    expect(out).toContain('Ran a command on the computer, changed letter.md, searched the web');
    expect(out).toContain('1 step did not work');
    expect(out).toContain('Done.');
    expect(out).not.toMatch(/rg -n|TODO|answered by|\+1/);
  });

  it('shows the details with the key that opens tool output, and in the full view', () => {
    const expanded = drawn(
      <SimpleViewContext.Provider value>
        <ToolExpansionContext.Provider value><TurnRow turn={turn(work)} /></ToolExpansionContext.Provider>
      </SimpleViewContext.Provider>,
    );
    expect(expanded).toContain('rg -n');
    expect(drawn(<TurnRow turn={turn(work)} />)).toContain('rg -n');
  });

  it('keeps the order of text and steps, and the task list as its own block', () => {
    const kinds = groupPlainSteps([
      { kind: 'tool', call: call('1', 'read', { path: 'a' }) },
      { kind: 'tool', call: call('2', 'todo_create', { title: 'x' }) },
      { kind: 'tool', call: call('3', 'read', { path: 'b' }) },
      { kind: 'tool', call: call('4', 'grep', { pattern: 'c' }) },
    ]).map((block) => block.kind);
    expect(kinds).toEqual(['plain_steps', 'tool', 'plain_steps']);
  });

  it('leaves the numbers out of the bottom bar and keeps the permission mode', () => {
    const bar = <BottomBar agent="main" model="gpt-5.4" conversationId="local_abc" permissionMode="bypass"
      tokens={{ input: 1000, output: 5 }} contextWindow={2000} hidesPersonal />;
    const simple = drawn(<SimpleViewContext.Provider value>{bar}</SimpleViewContext.Provider>);
    expect(simple).toContain('bypass');
    expect(simple).toContain('gpt-5.4');
    expect(simple).toContain('personal info hidden');
    expect(simple).not.toMatch(/xhigh|local_abc|1000/);
    expect(drawn(bar)).toMatch(/xhigh/);
  });

  it('says what allowing a request means and still shows the whole request', async () => {
    const decision = {
      id: 'q', executionId: 'e', waitGeneration: 0, expectedVersion: 0, kind: 'approval' as const,
      prompt: 'Run this command?', options: [], multi: false, allow_custom: false,
      detail: 'command: rm -r build', tool: 'bash', args: { command: 'rm -r build' }, scopes: ['once'],
    };
    const picker = <QuestionPicker client={{ send() {} }} decision={decision} onResolve={() => {}} />;
    const read = async (node: React.ReactElement) => {
      const view = renderWithKeys(node);
      try {
        await view.settle();
        return strip(view.frames.join(''));
      } finally {
        view.unmount();
      }
    };
    const simple = await read(<SimpleViewContext.Provider value>{picker}</SimpleViewContext.Provider>);
    expect(simple).toContain('The Agent wants to run the command below');
    expect(simple).toContain('rm -r build');
    expect(simple).toContain('Allow once');
    expect(await read(picker)).not.toContain('The Agent wants to run');
    setLanguage('zh');
    try {
      expect(await read(<SimpleViewContext.Provider value>{picker}</SimpleViewContext.Provider>)).toContain('执行下面的命令');
    } finally {
      setLanguage('en');
    }
  });
});

describe('hiding personal information in the terminal', () => {
  const pools = () => ({ styles: new StylePool(), chars: new CharPool(), links: new HyperlinkPool() });

  function screenOf(rows: string[], width: number): Screen {
    const { styles, chars, links } = pools();
    const screen = createScreen(width, rows.length, styles, chars, links);
    rows.forEach((row, y) => {
      let x = 0;
      for (const char of row) {
        const wide = /\p{Script=Han}/u.test(char);
        setCellAt(screen, x, y, { char, styleId: styles.none, width: wide ? CellWidth.Wide : CellWidth.Narrow, hyperlink: undefined });
        x += wide ? 2 : 1;
      }
    });
    return screen;
  }

  const rowOf = (screen: Screen, y: number): string => Array.from({ length: screen.width }, (_, x) => {
    const cell = cellAt(screen, x, y)!;
    return cell.width === CellWidth.SpacerTail ? '' : cell.char || ' ';
  }).join('').trimEnd();

  it('replaces the found characters and keeps every width', () => {
    const screen = screenOf(['mail anna@example.com now', '由 李小明 编写', 'C:\\Users\\anna\\notes.txt', 'nothing here'], 40);
    expect(coverText(screen, personalMatcher(['李小明']))).toBe(true);
    expect(rowOf(screen, 0)).toBe(`mail ${'•'.repeat(16)} now`);
    expect(rowOf(screen, 1)).toBe('由 ＊＊＊ 编写');
    expect(rowOf(screen, 2)).toBe('C:\\Users\\••••\\notes.txt');
    expect(rowOf(screen, 3)).toBe('nothing here');
    expect(coverText(screenOf(['nothing here'], 20), personalMatcher([]))).toBe(false);
  });

  it('finds a name and an address that were wrapped, also inside a panel', () => {
    const screen = screenOf(['│ Written by Anna │', '│ Lee today       │', 'open C:\\Users\\an', 'na\\notes.txt', 'Willow and Anna', 'came along'], 20);
    expect(coverText(screen, personalMatcher(['Anna Lee', 'low and']))).toBe(true);
    expect(rowOf(screen, 0)).toBe('│ Written by •••• │');
    expect(rowOf(screen, 1)).toBe('│ ••• today       │');
    expect(rowOf(screen, 2)).toBe('open C:\\Users\\••');
    expect(rowOf(screen, 3)).toBe('••\\notes.txt');
    expect(rowOf(screen, 4)).toBe('Willow and Anna');
  });
});

describe('hiding while the terminal is drawing', () => {
  it('covers at once, stays covered while something beside it changes, and comes back', async () => {
    const page = (count: number) => (
      <Box flexDirection="column">
        <Text>Written by anna@example.com</Text>
        <Text>{`count ${count}`}</Text>
      </Box>
    );
    const view = renderWithKeys(page(1));
    const since = async (act: () => void) => {
      const mark = view.frames.length;
      act();
      await view.settle();
      return strip(view.frames.slice(mark).join(''));
    };
    try {
      await view.settle();
      expect(strip(view.frames.join(''))).toContain('anna@example.com');
      expect(await since(() => view.cover(personalMatcher([])))).toContain('•'.repeat(16));
      const beside = await since(() => view.rerender(page(2)));
      expect(beside).toContain('2');
      expect(beside).not.toContain('anna');
      expect(await since(() => view.repaint())).toMatch(/Written by •{16}/);
      expect(await since(() => view.cover(null))).toContain('anna@example.com');
    } finally {
      view.unmount();
    }
  });
});

describe('where the terminal takes the view from', () => {
  let dir = '';
  afterEach(() => { if (dir) rmSync(dir, { recursive: true, force: true }); dir = ''; });

  it('reads config.json for the first frame and survives a broken one', () => {
    dir = mkdtempSync(join(tmpdir(), 'op-view-'));
    expect(storedView(dir)).toEqual({ simple: false, hidePersonal: false });
    writeFileSync(join(dir, 'config.json'), JSON.stringify({ interface: { view: 'simple', hide_personal: true } }));
    expect(storedView(dir)).toEqual({ simple: true, hidePersonal: true });
    writeFileSync(join(dir, 'config.json'), '{');
    expect(storedView(dir)).toEqual({ simple: false, hidePersonal: false });
  });

  it('reads the Worker\'s answer again after a change', () => {
    expect(viewIn({ settings: [{ key: 'interface.view', value: 'simple' }] })).toEqual({ simple: true, hidePersonal: false });
    expect(interfaceViewMayHaveChanged({ type: 'changed', topic: 'settings' })).toBe(true);
    expect(interfaceViewMayHaveChanged({ type: 'changed', topic: 'routing' })).toBe(false);
    expect(interfaceViewMayHaveChanged({ type: 'chat_response', data: { type: 'local_command', command: 'hide-personal' } })).toBe(true);
    expect(interfaceViewMayHaveChanged({ type: 'chat_response', data: { type: 'local_command', command: 'vim' } })).toBe(false);
  });
});
