import React from 'react';
import { describe, expect, it } from 'vitest';

import { render } from '../renderToFrame.js';
import { changeSummary, lineDiff, patchRows, wordDiff } from '../../src/components/tools/diff.js';
import {
  exploreGroupSummary,
  isReadOnlyTool,
  toolKind,
  toolView,
  type ViewLine,
} from '../../src/components/tools/toolView.js';
import { ToolExpansionContext, ToolRow } from '../../src/components/tools/ToolRow.js';
import type { ToolCall } from '../../src/components/Turn.js';
import {
  editStartLine,
  todoBoard,
  changedTask,
} from '../../src/screens/repl/wsHandlers/streamingHelpers.js';

const stripAnsi = (s: string): string => s.replace(/\x1b\[[0-9;?]*[A-Za-z]/g, '');
const texts = (lines: ViewLine[]) => lines.map((l) => (l.kind === 'text' ? l.text : `${l.row.kind}`));
const call = (over: Partial<ToolCall>): ToolCall => ({ id: 't', tool: 'bash', state: 'done', ...over });
const many = (n: number) => Array.from({ length: n }, (_, i) => `line ${i + 1}`).join('\n');

describe('line diff', () => {
  it('numbers changes and keeps three lines of context', () => {
    const before = many(12);
    const after = before.replace('line 6', 'line six');
    const diff = lineDiff(before, after, 40);
    expect(diff.added).toBe(1);
    expect(diff.removed).toBe(1);
    const shown = diff.rows.map((r) => (r.kind === 'gap' ? '⋮' : `${r.kind}:${r.text}:${r.oldNo ?? ''}/${r.newNo ?? ''}`));
    expect(shown).toEqual([
      'context:line 3:42/42', 'context:line 4:43/43', 'context:line 5:44/44',
      'remove:line 6:45/', 'add:line six:/45',
      'context:line 7:46/46', 'context:line 8:47/47', 'context:line 9:48/48',
    ]);
  });

  it('folds unchanged runs between hunks', () => {
    const before = many(20);
    const after = before.replace('line 2\n', 'line two\n').replace('line 19', 'line nineteen');
    expect(lineDiff(before, after).rows.some((r) => r.kind === 'gap')).toBe(true);
  });

  it('reads unified and apply_patch bodies', () => {
    const rows = patchRows('*** Begin Patch\n*** Update File: a.py\n@@ -3,2 +3,2 @@\n keep\n-old\n+new\n*** End Patch');
    expect(rows.added).toBe(1);
    expect(rows.removed).toBe(1);
    expect(rows.rows[1]).toMatchObject({ kind: 'remove', text: 'old', oldNo: 4 });
  });

  it('computes intra-line word diffs without marking leading indentation changed', () => {
    const { oldSpans, newSpans } = wordDiff('  const count = 1;', '    const count = 2;');
    expect(oldSpans.some((s) => s.changed && /^\s+$/.test(s.text))).toBe(false);
    expect(newSpans.some((s) => s.changed && /^\s+$/.test(s.text))).toBe(false);
    expect(oldSpans.filter((s) => s.changed).map((s) => s.text)).toEqual(['1']);
    expect(newSpans.filter((s) => s.changed).map((s) => s.text)).toEqual(['2']);
  });

  it('attaches word-diff spans onto paired remove/add rows in lineDiff and patchRows', () => {
    const diff = lineDiff('const a = 1;', 'const a = 2;', 1);
    const rem = diff.rows.find((r) => r.kind === 'remove');
    const add = diff.rows.find((r) => r.kind === 'add');
    expect(rem && rem.kind === 'remove' && rem.spans?.some((s) => s.changed && s.text === '1')).toBe(true);
    expect(add && add.kind === 'add' && add.spans?.some((s) => s.changed && s.text === '2')).toBe(true);

    const patched = patchRows('@@ -1,1 +1,1 @@\n-foo(1)\n+foo(2)');
    const pAdd = patched.rows.find((r) => r.kind === 'add');
    expect(pAdd && pAdd.kind === 'add' && pAdd.spans?.some((s) => s.changed && s.text === '2')).toBe(true);
  });

  it('summarises counts in words', () => {
    expect(changeSummary(5, 2)).toBe('Added 5 lines, removed 2 lines');
    expect(changeSummary(1, 0)).toBe('Added 1 line');
    expect(changeSummary(0, 0)).toBe('No changes');
  });
});

describe('tool views', () => {
  it('maps other providers’ tool names onto ours', () => {
    expect(toolKind('Bash')).toBe('bash');
    expect(toolKind('ptc_execute')).toBe('bash');
    expect(toolKind('MultiEdit')).toBe('edit');
    expect(toolKind('TodoWrite')).toBe('todo');
    expect(toolKind('Task')).toBe('agent');
    expect(toolKind('web_fetch')).toBe('generic');
    expect(isReadOnlyTool('read')).toBe(true);
    expect(isReadOnlyTool('grep')).toBe(true);
    expect(isReadOnlyTool('bash')).toBe(false);
    expect(
      exploreGroupSummary([
        call({ tool: 'read' }),
        call({ tool: 'read' }),
        call({ tool: 'grep' }),
      ]),
    ).toBe('Explored 2 files, 1 search');
  });

  it('a running translation says so', () => {
    const view = toolView(call({ tool: 'translate_document', state: 'running', input: '{"file_path":"/p/report.docx","language":"German"}' }));
    expect(view.arg).toBe('/p/report.docx');
    expect(texts(view.lines)).toEqual(['Translating…']);
  });

  it('bash folds to three lines with an accurate count and the expand key', () => {
    const view = toolView(call({ input: '{"command":"seq 10"}', result: many(10) }), { expandKey: 'ctrl+o' });
    expect(view.arg).toBe('seq 10');
    expect(texts(view.lines)).toEqual(['line 1', 'line 2', 'line 3', '… +7 lines (ctrl+o to expand)']);
    // The server previewed 10 of 400 lines: the count is the whole output.
    const long = toolView(call({ input: '{"command":"x"}', result: many(10), totalLines: 400 }), { expandKey: 'ctrl+o' });
    expect(texts(long.lines).at(-1)).toBe('… +397 lines (ctrl+o to expand)');
    // One hidden line is shown instead of a note about it.
    expect(texts(toolView(call({ result: many(4) })).lines)).toEqual(['line 1', 'line 2', 'line 3', 'line 4']);
    expect(texts(toolView(call({ result: many(10) }), { expanded: true }).lines)).toHaveLength(10);
  });

  it('read and search show one quantified line until expanded', () => {
    const read = toolView(call({ tool: 'read', input: '{"file_path":"/a/b.py"}', result: '# b.py (lines 1-3 of 3)\n     1\tx\n     2\ty\n     3\tz' }));
    expect(read.arg).toBe('/a/b.py');
    expect(texts(read.lines)).toEqual(['Read 3 lines']);
    const grep = toolView(call({ tool: 'grep', input: '{"pattern":"foo","path":"/src"}', result: '/src/a.ts\n/src/b.ts' }));
    expect(grep.arg).toBe('"foo" in /src');
    expect(texts(grep.lines)).toEqual(['Found 2 files']);
    expect(texts(toolView(call({ tool: 'grep', input: '{"pattern":"foo","output_mode":"content"}', result: 'a:1:foo' })).lines)).toEqual(['Found 1 match']);
    // What the tools write beside the files is no file: how many there are, that there are none, and notes.
    const found = (tool: string, result: string, input = '{"pattern":"foo"}') => texts(toolView(call({ tool, input, result })).lines);
    const none = ' (ignored files are left out; `include_ignored=true` searches them)';
    expect(found('glob', '# 2 matches\nC:\\p\\a.py\nC:\\p\\b.py')).toEqual(['Found 2 files']);
    expect(found('glob', '# 812 matches (showing 500 newest)\na\nb')).toEqual(['Found 812 files']);
    expect(found('glob', `No matches for '*.rs' under C:\\p${none}`)).toEqual(['No matches']);
    expect(found('grep', `No matches${none}`)).toEqual(['No matches']);
    expect(found('grep', 'a\nb\n[Some files could not be searched, the first: x]')).toEqual([
      'Found 2 files', '[Some files could not be searched, the first: x]']);
    expect(found('grep', "[outside worktree] 'C:/x' is outside the active worktree 'C:/w'; proceeding anyway.\na")[0]).toBe('Found 1 file');
    expect(found('grep', 'a\nb\n[More results follow these 2 lines; narrow pattern, path, glob or file_type.]')).toEqual(['Found 2 files or more']);
    expect(found('grep', 'C:\\p\\a-1.py:7:foo\nC:\\p\\a-1.py-8-x\n--\nb.py:1:foo', '{"pattern":"foo","output_mode":"content"}')).toEqual(['Found 2 matches']);
    expect(found('grep', 'Error: path not found: C:\\x')).toEqual(['Error: path not found: C:\\x']);
    expect(texts(toolView(call({ tool: 'glob', input: '{"pattern":"*.md"}', result: 'No matches' })).lines)).toEqual(['No matches']);
    expect(toolView(call({ tool: 'grep', input: '{"pattern":"foo"}', result: '/a\n/b' }), { expanded: true }).lines).toHaveLength(3);
  });

  it('edit shows a counted, numbered diff when the line is known', () => {
    const input = JSON.stringify({ file_path: '/f.py', old_string: 'a\nb\n', new_string: 'a\nB\nc\n' });
    const view = toolView(call({ tool: 'edit', input, result: 'ok', startLine: 10 }));
    expect(texts(view.lines)).toEqual(['Added 2 lines, removed 1 line', 'context', 'remove', 'add', 'add']);
    const first = view.lines[1]!;
    expect(first.kind === 'diff' && first.row.kind !== 'gap' && first.row.oldNo).toBe(10);
    // Unknown position: no numbers rather than wrong ones.
    const bare = toolView(call({ tool: 'edit', input, result: 'ok' }));
    expect(bare.lines.every((l) => l.kind !== 'diff' || l.numberWidth === 0)).toBe(true);
    // A refused edit reads as its error.
    const failed = toolView(call({ tool: 'edit', input, result: 'Error: file not found: /f.py' }));
    expect(failed.lines[0]).toMatchObject({ tone: 'error' });
  });

  it('write shows the head of the new file', () => {
    const view = toolView(call({ tool: 'write', input: JSON.stringify({ file_path: '/n.txt', content: many(8) }) }), { expandKey: 'ctrl+o' });
    expect(texts(view.lines)).toEqual(['Wrote 8 lines', 'add', 'add', 'add', '… +5 lines (ctrl+o to expand)']);
  });

  it('a sub-agent says how long it ran and the head of its reply', () => {
    const running = toolView(call({ tool: 'agent', state: 'running', input: '{"description":"Survey","prompt":"go"}' }));
    expect(running.arg).toBe('Survey');
    expect(texts(running.lines)).toEqual(['Running…']);
    const done = toolView(call({ tool: 'agent', input: '{"description":"Survey"}', result: 'found it', startedAt: 0, endedAt: 130_000 }));
    expect(texts(done.lines)).toEqual(['Done (2m 10s)', 'found it']);
    const bg = toolView(call({ tool: 'agent', input: '{"description":"S","run_in_background":true}', result: 'execution exec_1' }));
    expect(texts(bg.lines)[0]).toBe('Started in the background');
  });

  it('todo calls draw the board', () => {
    const view = toolView(call({
      tool: 'todo_update',
      input: '{"todo_id":"2","status":"in_progress"}',
      result: 'Todo #2 updated (status)',
      board: [
        { subject: 'Read code', status: 'completed' },
        { subject: 'Write tests', status: 'in_progress' },
        { subject: 'Ship', status: 'pending' },
      ],
    }));
    expect(texts(view.lines)).toEqual(['☒ Read code', '◼ Write tests', '☐ Ship']);
    expect(view.lines[0]).toMatchObject({ strike: true });
    expect(view.lines[1]).toMatchObject({ bold: true });
    // A task call draws the task's title, its progress and its steps.
    const task = toolView(call({
      tool: 'task_step',
      input: '{"next":true}',
      result: 'Task: 1 of 2 done',
      boardTitle: 'Fold the agent list',
      board: [
        { subject: 'Read code', status: 'completed' },
        { subject: 'Restyle', status: 'in_progress' },
        { subject: 'Old idea', status: 'dropped' },
        { subject: 'Ship', status: 'pending' },
      ],
    }));
    expect(task.arg).toBe('next');
    expect(texts(task.lines)).toEqual(['Fold the agent list 1/3', '☒ Read code', '◼ Restyle', '☒ Old idea', '☐ Ship']);
    expect(task.lines[3]).toMatchObject({ strike: true, tone: 'muted' });
    expect(toolView(call({ tool: 'task_start', input: '{"title":"Fold the agent list"}' })).arg).toBe('Fold the agent list');
    expect(toolKind('task')).toBe('agent');
    // Claude Code's TodoWrite carries the board in its own arguments.
    const write = toolView(call({ tool: 'TodoWrite', input: JSON.stringify({ todos: [{ content: 'A', status: 'pending' }] }) }));
    expect(texts(write.lines)).toEqual(['☐ A']);
  });

  it('a failed call shows its error, and plain inputs stay the argument', () => {
    const view = toolView(call({ state: 'failed', input: 'ls /nope', result: 'No such file' }));
    expect(view.arg).toBe('ls /nope');
    expect(view.lines[0]).toMatchObject({ text: 'No such file', tone: 'error' });
  });

  it('a call that did not run says why, and one that waits says for what', () => {
    const said = (over: Partial<ToolCall>) => toolView(call({ input: 'ls', ...over })).lines;
    expect(said({ state: 'waiting', reason: 'approval' })).toEqual([{ kind: 'text', text: 'Waits for approval', tone: 'muted' }]);
    expect(said({ state: 'not_run', reason: 'declined', note: 'use rg', result: '[blocked by mode] …' }))
      .toEqual([{ kind: 'text', text: 'Declined: use rg', tone: 'muted' }]);
    expect(said({ state: 'not_run', reason: 'blocked', result: 'a rule denies it' })).toMatchObject([{ text: 'Not allowed' }, { text: 'a rule denies it' }]);
  });
});

describe('ToolRow', () => {
  it('draws the header, the gutter and the folded body', () => {
    const { lastFrame } = render(
      <ToolRow call={call({ tool: 'bash', input: '{"command":"seq 10"}', result: many(10) })} />,
    );
    const out = stripAnsi(lastFrame() ?? '');
    expect(out).toContain('● bash(seq 10)');
    expect(out).toContain('⎿ line 1');
    expect(out).toContain('… +7 lines (ctrl+o to expand)');
  });

  it('shows everything while expanded', () => {
    const { lastFrame } = render(
      <ToolExpansionContext.Provider value>
        <ToolRow call={call({ tool: 'bash', input: '{"command":"seq 10"}', result: many(10) })} />
      </ToolExpansionContext.Provider>,
    );
    const out = stripAnsi(lastFrame() ?? '');
    expect(out).toContain('line 10');
    expect(out).not.toContain('to expand');
  });

  it('draws diff rows with numbers, signs, and duration badges', () => {
    const input = JSON.stringify({ file_path: '/f.py', old_string: 'old', new_string: 'new' });
    const { lastFrame } = render(
      <ToolRow call={call({ tool: 'edit', input, result: 'ok', startLine: 7, startedAt: 0, endedAt: 2000 })} />,
    );
    const out = stripAnsi(lastFrame() ?? '');
    expect(out).toContain('edit(/f.py) (2s)');
    expect(out).toContain('Added 1 line, removed 1 line');
    expect(out).toMatch(/7 - old/);
    expect(out).toMatch(/7 \+ new/);
  });

  it('pads diff line numbers to at least 3 chars and renders todo progress bars', () => {
    const input = JSON.stringify({ file_path: '/f.py', old_string: 'a', new_string: 'b' });
    const view = toolView(call({ tool: 'edit', input, result: 'ok', startLine: 7 }));
    const diffLine = view.lines.find((l) => l.kind === 'diff');
    expect(diffLine && diffLine.kind === 'diff' && diffLine.numberWidth).toBe(3);

    const { lastFrame } = render(
      <ToolRow
        call={call({
          tool: 'task_step',
          input: '{"next":true}',
          boardTitle: 'Ship',
          board: [
            { subject: 'One', status: 'completed' },
            { subject: 'Two', status: 'in_progress' },
          ],
        })}
      />,
    );
    const out = stripAnsi(lastFrame() ?? '');
    expect(out).toContain('Ship 1/2');
    expect(out).toContain('▓▓▓░░░');

    const writeView = toolView(call({ tool: 'write', input: JSON.stringify({ file_path: '/w.txt', content: 'hi' }) }));
    const writeDiff = writeView.lines.find((l) => l.kind === 'diff');
    expect(writeDiff && writeDiff.kind === 'diff' && writeDiff.numberWidth).toBe(3);

    const editRender = stripAnsi(
      render(
        <ToolRow call={call({ tool: 'edit', input: JSON.stringify({ file_path: '/f.py', old_string: 'old', new_string: 'new' }), result: 'ok', startLine: 7 })} />,
      ).lastFrame() ?? '',
    );
    expect(editRender).toContain('+1');
    expect(editRender).toContain('-1');
  });
});

describe('what a watched call shows beside its row', () => {
  it('locate an edit in its file', () => {
    const input = JSON.stringify({ file_path: '/f', new_string: 'needle' });
    expect(editStartLine(input, () => 'a\nb\nneedle\n')).toBe(3);
    expect(editStartLine(input, () => 'needle needle')).toBeUndefined();
    expect(editStartLine(input, () => { throw new Error('remote'); })).toBeUndefined();
  });

  it('read the saved board of the shown agent', () => {
    const board = todoBoard([{ subject: 'A', status: 'pending' }, { nope: 1 }, { subject: 'B' }]);
    expect(board).toEqual([{ subject: 'A', status: 'pending' }, { subject: 'B', status: 'pending' }]);
    // A `todos_update` frame: the last changed segment of the shown agent.
    const changed = [
      { anchor_id: 'r1', plan_id: 'T1', title: 'Old', state: 'displaced', todos: [{ id: '1', subject: 'X', status: 'dropped' }] },
      { anchor_id: 'r1', plan_id: 'T2', title: 'New', state: 'running', todos: [{ id: '2', subject: 'Y', status: 'in_progress' }] },
      { anchor_id: 'r9', plan_id: 'T3', scope: 'agent:reviewer', title: 'Theirs', todos: [] },
    ];
    expect(changedTask(changed)).toEqual({ title: 'New', board: [{ subject: 'Y', status: 'in_progress' }] });
    expect(changedTask(undefined)).toBeNull();
  });
});
