/**
 * What a tool call looks like in the transcript, as plain data.
 *
 * Every tool gets one header line — status glyph, bold name, the
 * argument that says what it acted on — and under a `⎿` gutter either a
 * quantified summary ("Read 52 lines", "Found 8 files", "Added 5 lines,
 * removed 2 lines") or its output, folded to a few lines with an
 * accurate "… +N lines (ctrl+o to expand)". Claude Code's per-tool
 * renderers set the summaries; Codex sets the head-plus-count fold;
 * opencode the split between one-line tools (read, search) and block
 * tools (bash, edit, agent, todo). See
 * docs/reference/design/cli/tui-upgrade.html.
 */
import type { ToolCall, TodoItem } from '../Turn.js';
import { callNote, callWords } from '../../../../web/lib/chat/transcript/model/call-state.ts';
import { changeSummary, lineDiff, patchRows, type DiffRow } from './diff.js';
import { tr } from '../../i18n.js';

export type Tone = 'text' | 'muted' | 'error' | 'add' | 'remove' | 'active' | 'done';

export type ViewLine =
  | {
      kind: 'text';
      text: string;
      tone: Tone;
      bold?: boolean;
      strike?: boolean;
      progress?: { done: number; total: number };
      diffStats?: { added: number; removed: number };
    }
  | { kind: 'diff'; row: DiffRow; numberWidth: number };

export interface ToolView {
  /** Display name, as the tool is called. */
  name: string;
  /** What it acted on: a path, a command, a pattern. */
  arg?: string;
  /** Formatted duration for non-agent calls >= 1s. */
  duration?: string;
  lines: ViewLine[];
}

/** Lines a folded result keeps (Claude Code's three). */
export const FOLD_LINES = 3;
/** Rows a folded diff keeps. */
export const FOLD_DIFF_ROWS = 12;

/** The kind of renderer a tool name gets; other providers' spellings
 *  (Claude Code's `Bash`, `Edit`, `TodoWrite`, `Task`) map onto ours. */
export type ToolKind =
  | 'bash' | 'read' | 'edit' | 'write' | 'patch' | 'search' | 'list'
  | 'agent' | 'todo' | 'generic';

export function toolKind(tool: string): ToolKind {
  const name = tool.toLowerCase();
  if (name === 'bash' || name === 'shell' || name === 'exec_command'
    || name === 'execute_code' || name === 'ptc_execute') return 'bash';
  if (name === 'read' || name === 'notebookread') return 'read';
  if (name === 'edit' || name === 'multiedit' || name === 'str_replace') return 'edit';
  if (name === 'write') return 'write';
  if (name === 'apply_patch') return 'patch';
  if (name === 'grep' || name === 'glob' || name === 'search') return 'search';
  if (name === 'list' || name === 'ls') return 'list';
  if (name === 'agent' || name === 'task') return 'agent';
  if (name === 'task_start' || name === 'task_step' || name === 'task_list' || name.startsWith('todo')) return 'todo';
  return 'generic';
}

export function isReadOnlyTool(tool: string): boolean {
  const kind = toolKind(tool);
  return kind === 'read' || kind === 'search' || kind === 'list';
}

export function exploreGroupSummary(calls: ToolCall[]): string {
  let reads = 0;
  let searches = 0;
  let lists = 0;
  for (const call of calls) {
    const kind = toolKind(call.tool);
    if (kind === 'read') reads++;
    else if (kind === 'search') searches++;
    else if (kind === 'list') lists++;
  }
  const parts: string[] = [];
  if (reads > 0) parts.push(`${reads} ${tr(reads === 1 ? 'file' : 'files', '个文件')}`);
  if (searches > 0) parts.push(`${searches} ${tr(searches === 1 ? 'search' : 'searches', '次搜索')}`);
  if (lists > 0) parts.push(`${lists} ${tr(lists === 1 ? 'dir' : 'dirs', '个目录')}`);
  return tr(`Explored ${parts.join(', ') || tr(`${calls.length} calls`, `${calls.length} 次调用`)}`, `查看了 ${parts.join(', ') || tr(`${calls.length} calls`, `${calls.length} 次调用`)}`);
}

export function parseArgs(input?: string): Record<string, unknown> {
  if (!input) return {};
  try {
    const value = JSON.parse(input);
    if (!value || typeof value !== 'object' || Array.isArray(value)) return {};
    // The runtime's task progress, not the tool's own argument.
    const { task_progress: _progress, ...args } = value as Record<string, unknown>;
    return args;
  } catch {
    return {};
  }
}

const str = (v: unknown): string | undefined => (typeof v === 'string' && v ? v : undefined);

const outputLines = (text: string | undefined): string[] => {
  if (!text) return [];
  const lines = text.replace(/\s+$/, '').split('\n');
  return lines.length === 1 && lines[0] === '' ? [] : lines;
};

const firstLine = (text: string): string => text.split('\n', 1)[0] ?? '';

function argOf(kind: ToolKind, args: Record<string, unknown>, raw?: string): string | undefined {
  switch (kind) {
    case 'bash': return str(args.command) ?? str(args.cmd) ?? str(args.code);
    case 'read':
    case 'edit':
    case 'write': return str(args.file_path) ?? str(args.path) ?? str(args.notebook_path);
    case 'patch': {
      const patch = str(args.patch) ?? str(args.input) ?? '';
      const files = [...patch.matchAll(/^\*\*\* (?:Add|Update|Delete) File: (.+)$/gm)].map((m) => m[1]!.trim());
      return files.length ? files.join(', ') : undefined;
    }
    case 'search': {
      const pattern = str(args.pattern) ?? str(args.query);
      const where = str(args.path);
      return pattern ? (where ? tr(`"${pattern}" in ${where}`, `在 ${where} 中搜索“${pattern}”`) : `"${pattern}"`) : undefined;
    }
    case 'list': return str(args.path);
    case 'agent': return str(args.description) ?? (str(args.prompt) ? firstLine(str(args.prompt)!) : undefined);
    case 'todo': return str(args.title) ?? str(args.subject)
      ?? (str(args.todo_id) ? `#${str(args.todo_id)}` : undefined)
      ?? (str(args.outcome) ? 'done' : undefined)
      ?? (typeof args.step === 'number' && args.step > 0 ? `#${args.step}` : undefined)
      ?? (args.next === true ? 'next' : undefined);
    default: {
      const first = Object.values(args).find((v) => typeof v === 'string' && v) as string | undefined;
      if (first) return firstLine(first);
      return raw && raw !== '{}' ? raw : undefined;
    }
  }
}

const COUNTED: Record<string, string> = { line: '行', match: '个匹配项', file: '个文件', entry: '个条目' };
const plural = (n: number, word: string) =>
  tr(`${n} ${word}${n === 1 ? '' : word.endsWith('ch') ? 'es' : 's'}`, `${n} ${COUNTED[word] ?? word}`);

/** What `glob` and `grep` write beside the files: `[More results follow …]`, `[outside worktree] …`. */
const SEARCH_NOTE = /^\[(?:outside worktree\].*|.*\])$/;

/** Output folded to FOLD_LINES with a count of the rest. */
function folded(
  lines: string[],
  expanded: boolean,
  expandKey: string,
  tone: Tone,
  total?: number,
): ViewLine[] {
  const all = total && total > lines.length ? total : lines.length;
  // One hidden line costs the same row as the note about it.
  const keep = expanded || all <= FOLD_LINES + 1 ? lines.length : FOLD_LINES;
  const out: ViewLine[] = lines.slice(0, keep).map((text) => ({ kind: 'text', text, tone }));
  const hidden = all - keep;
  if (hidden > 0) {
    const hint = expanded || !expandKey ? '' : tr(` (${expandKey} to expand)`, `（按 ${expandKey} 展开）`);
    out.push({ kind: 'text', text: `… +${plural(hidden, 'line')}${hint}`, tone: 'muted' });
  }
  return out;
}

const summary = (text: string, tone: Tone = 'muted'): ViewLine => ({ kind: 'text', text, tone });

function diffLines(rows: DiffRow[], expanded: boolean, expandKey: string): ViewLine[] {
  const numbers = rows.flatMap((r) => (r.kind === 'gap' ? [] : [r.oldNo ?? 0, r.newNo ?? 0]));
  const rawWidth = Math.max(0, ...numbers.map((n) => (n ? String(n).length : 0)));
  // Minimum 3-digit gutter width when line numbers are present prevents jitter across 99->100.
  const numberWidth = rawWidth > 0 ? Math.max(3, rawWidth) : 0;
  const keep = expanded || rows.length <= FOLD_DIFF_ROWS + 1 ? rows.length : FOLD_DIFF_ROWS;
  const out: ViewLine[] = rows.slice(0, keep).map((row) => ({ kind: 'diff', row, numberWidth }));
  if (rows.length > keep) {
    const hint = expandKey ? tr(` (${expandKey} to expand)`, `（按 ${expandKey} 展开）`) : '';
    out.push(summary(`… +${plural(rows.length - keep, 'line')}${hint}`));
  }
  return out;
}

const TODO_MARK: Record<string, string> = { completed: '☒', in_progress: '◼', pending: '☐', dropped: '☒' };
const SETTLED = new Set(['completed', 'dropped']);

/** A task's steps; under a title, the title and the steps done out of the
 *  ones that count (a dropped step is not counted). */
function boardLines(board: TodoItem[], title?: string): ViewLine[] {
  const counted = board.filter((item) => item.status !== 'dropped');
  const doneCount = counted.filter((item) => item.status === 'completed').length;
  const head: ViewLine[] = title
    ? [{
        kind: 'text',
        text: counted.length ? `${title} ${doneCount}/${counted.length}` : title,
        tone: 'text',
        ...(counted.length ? { progress: { done: doneCount, total: counted.length } } : {}),
      }]
    : [];
  return [...head, ...board.map((item) => ({
    kind: 'text' as const,
    text: `${TODO_MARK[item.status] ?? '☐'} ${item.subject}`,
    tone: SETTLED.has(item.status) ? 'muted' as const : item.status === 'in_progress' ? 'active' as const : 'text' as const,
    bold: item.status === 'in_progress',
    strike: SETTLED.has(item.status),
  }))];
}

/** Todos written by a Claude-Code-style `TodoWrite` call's own arguments. */
function boardFromArgs(args: Record<string, unknown>): TodoItem[] | undefined {
  if (!Array.isArray(args.todos)) return undefined;
  return args.todos.flatMap((t) => {
    if (!t || typeof t !== 'object') return [];
    const row = t as Record<string, unknown>;
    const subject = str(row.content) ?? str(row.subject) ?? str(row.title);
    return subject ? [{ subject, status: str(row.status) ?? 'pending' }] : [];
  });
}

export function formatDuration(ms: number): string {
  const s = Math.max(0, Math.round(ms / 1000));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  return `${m}m ${s % 60}s`;
}

export function toolView(call: ToolCall, opts: { expanded?: boolean; expandKey?: string } = {}): ToolView {
  const expanded = !!opts.expanded;
  const expandKey = opts.expandKey ?? '';
  const kind = toolKind(call.tool);
  const args = parseArgs(call.input);
  // An input that is not JSON (an older frame, a provider's own summary)
  // is the argument as it stands.
  const plainInput = call.input && !call.input.trim().startsWith('{') ? firstLine(call.input) : undefined;
  const arg = argOf(kind, args, call.input) ?? plainInput;
  const durationMs =
    kind !== 'agent' && call.startedAt !== undefined && call.endedAt !== undefined
      ? call.endedAt - call.startedAt
      : undefined;
  const duration = durationMs !== undefined && durationMs >= 1000 ? formatDuration(durationMs) : undefined;
  const view: ToolView = { name: call.tool, arg, ...(duration ? { duration } : {}), lines: [] };
  const result = call.result;
  const lines = outputLines(result);

  const said = callNote(call, tr);
  if (said) {
    // What was declined is said with the person's words; for the others the output says more.
    const more = call.reason === 'declined' ? [] : folded(lines, expanded, expandKey, 'muted', call.totalLines);
    view.lines = [summary(said, callWords(call).tone === 'error' ? 'error' : 'muted'), ...more];
    return view;
  }
  if (call.state === 'failed') {
    view.lines = folded(lines.length ? lines : [tr('failed', '失败')], expanded, expandKey, 'error', call.totalLines);
    return view;
  }

  switch (kind) {
    case 'bash': {
      if (call.state === 'running') {
        view.lines = lines.length ? folded(lines, expanded, expandKey, 'muted') : [summary(tr('Running…', '正在运行…'))];
      } else {
        view.lines = lines.length
          ? folded(lines, expanded, expandKey, 'muted', call.totalLines)
          : [summary(tr('(no output)', '（无输出）'))];
      }
      return view;
    }
    case 'read': {
      if (call.state === 'running') { view.lines = [summary(tr('Reading…', '正在读取…'))]; return view; }
      const numbered = lines.filter((l) => /^\s*\d+\t/.test(l));
      view.lines = [summary(numbered.length ? tr(`Read ${plural(numbered.length, 'line')}`, `读取了 ${plural(numbered.length, 'line')}`) : firstLine(result ?? '') || tr('Read', '已读取'))];
      if (expanded) view.lines.push(...lines.map((text) => ({ kind: 'text' as const, text, tone: 'muted' as const })));
      return view;
    }
    case 'search':
    case 'list': {
      if (call.state === 'running') { view.lines = [summary(tr('Searching…', '正在搜索…'))]; return view; }
      if (kind === 'search' && /^Error: /.test(result ?? '')) {
        view.lines = folded(lines, expanded, expandKey, 'error', call.totalLines);
        return view;
      }
      const contentMode = str(args.output_mode) === 'content';
      // Beside the files or lines found, `glob` and `grep` write how many there are, `No matches`, and notes in brackets.
      const total = kind === 'search' ? /^# (\d+) matches/.exec(lines.find((l) => l.startsWith('# ')) ?? '')?.[1] : undefined;
      const hits = kind === 'list' ? lines.filter(Boolean)
        : lines.filter((l) => l && l !== '--' && !/^No matches( for |$| \()/.test(l) && !/^# \d+ matches/.test(l) && !SEARCH_NOTE.test(l));
      const notes = kind === 'list' ? [] : lines.filter((l) => SEARCH_NOTE.test(l));
      // A line of context has `-` where a match has `:`, and is none.
      const found = contentMode ? hits.filter((l) => !/^.+?-\d+-/.test(l) || /:\d+:/.test(l)).length : total ? Number(total) : hits.length;
      const noun = kind === 'list' ? 'entry' : contentMode ? 'match' : 'file';
      const more = notes.some((l) => l.startsWith('[More results follow')) ? tr(' or more', ' 或更多') : '';
      const count = noun === 'entry' ? tr(`${found} ${found === 1 ? 'entry' : 'entries'}`, `${found} 个条目`) : plural(found, noun);
      view.lines = [summary(hits.length ? `${kind === 'list' ? tr('Listed', '列出') : tr('Found', '找到')} ${count}${more}` : tr('No matches', '没有匹配项'))];
      if (!more) view.lines.push(...notes.map((text) => ({ kind: 'text' as const, text, tone: 'muted' as const })));
      if (expanded) view.lines.push(...hits.map((text) => ({ kind: 'text' as const, text, tone: 'muted' as const })));
      return view;
    }
    case 'edit': {
      const before = str(args.old_string) ?? str(args.old_str) ?? '';
      const after = str(args.new_string) ?? str(args.new_str) ?? '';
      if (call.state === 'running') { view.lines = [summary(tr('Editing…', '正在编辑…'))]; return view; }
      if (result && /^error/i.test(result.trim())) {
        view.lines = folded(lines, expanded, expandKey, 'error');
        return view;
      }
      const diff = lineDiff(before, after, call.startLine ?? 1);
      if (call.startLine === undefined) {
        // Where the edit sits in the file is unknown: no numbers beat wrong ones.
        diff.rows = diff.rows.map((r) => (r.kind === 'gap' ? r : { ...r, oldNo: undefined, newNo: undefined }));
      }
      view.lines = [
        { kind: 'text', text: changeSummary(diff.added, diff.removed), tone: 'muted', diffStats: { added: diff.added, removed: diff.removed } },
        ...diffLines(diff.rows, expanded, expandKey),
      ];
      return view;
    }
    case 'patch': {
      const patch = str(args.patch) ?? str(args.input) ?? '';
      if (call.state === 'running') { view.lines = [summary(tr('Applying patch…', '正在应用补丁…'))]; return view; }
      const diff = patchRows(patch);
      view.lines = [
        { kind: 'text', text: changeSummary(diff.added, diff.removed), tone: 'muted', diffStats: { added: diff.added, removed: diff.removed } },
        ...diffLines(diff.rows, expanded, expandKey),
      ];
      return view;
    }
    case 'write': {
      if (call.state === 'running') { view.lines = [summary(tr('Writing…', '正在写入…'))]; return view; }
      const content = outputLines(str(args.content));
      view.lines = [summary(content.length ? tr(`Wrote ${plural(content.length, 'line')}`, `写入了 ${plural(content.length, 'line')}`) : firstLine(result ?? '') || tr('Wrote', '已写入'))];
      const rows: DiffRow[] = content.map((text, i) => ({ kind: 'add', text, newNo: i + 1 }));
      const keep = expanded || rows.length <= FOLD_LINES + 1 ? rows.length : FOLD_LINES;
      const width = Math.max(3, String(rows.length).length);
      view.lines.push(...rows.slice(0, keep).map((row) => ({ kind: 'diff' as const, row, numberWidth: width })));
      if (rows.length > keep) {
        view.lines.push(summary(`… +${plural(rows.length - keep, 'line')}${expandKey ? tr(` (${expandKey} to expand)`, `（按 ${expandKey} 展开）`) : ''}`));
      }
      return view;
    }
    case 'agent': {
      const elapsed = call.startedAt !== undefined && call.endedAt !== undefined ? formatDuration(call.endedAt - call.startedAt) : undefined;
      if (call.state === 'running') {
        view.lines = [summary(tr('Running…', '正在运行…'), 'active')];
        return view;
      }
      if (args.run_in_background === true) {
        view.lines = [summary(tr('Started in the background', '已在后台启动')), ...folded(lines, expanded, expandKey, 'muted').slice(0, expanded ? undefined : 1)];
        return view;
      }
      view.lines = [summary(elapsed ? tr(`Done (${elapsed})`, `完成（${elapsed}）`) : tr('Done', '完成'), 'done'), ...folded(lines, expanded, expandKey, 'muted', call.totalLines)];
      return view;
    }
    case 'todo': {
      const board = call.board ?? boardFromArgs(args);
      if ((board && board.length) || call.boardTitle) {
        view.lines = boardLines(board ?? [], call.boardTitle);
        return view;
      }
      view.lines = call.state === 'running' ? [summary(tr('Updating…', '正在更新…'))] : folded(lines, expanded, expandKey, 'muted');
      return view;
    }
    default: {
      if (call.state === 'running') {
        // How far it is stands in the activity line, as for every call that says so.
        view.lines = call.tool === 'translate_document' ? [summary(tr('Translating…', '正在翻译…'))] : [];
        return view;
      }
      view.lines = folded(lines, expanded, expandKey, 'muted', call.totalLines);
      return view;
    }
  }
}
