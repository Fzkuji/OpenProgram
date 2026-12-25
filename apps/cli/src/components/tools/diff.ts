/**
 * Line diff for edit results: which lines an edit removed and added,
 * with line numbers and three lines of context, the shape Claude Code's
 * StructuredDiff and Codex's diff_render draw.
 */

import { tr } from '../../i18n.js';

export interface WordSpan {
  text: string;
  changed: boolean;
}

export type DiffRow =
  | { kind: 'context'; text: string; oldNo?: number; newNo?: number }
  | { kind: 'add' | 'remove'; text: string; oldNo?: number; newNo?: number; spans?: WordSpan[] }
  | { kind: 'gap' };

export interface LineDiff {
  rows: DiffRow[];
  added: number;
  removed: number;
}

const MAX_WORD_DIFF_LEN = 300;
const MAX_WORD_DIFF_CELLS = 10_000;

function pushWordSpan(spans: WordSpan[], text: string, changed: boolean): void {
  if (!text) return;
  const last = spans[spans.length - 1];
  if (last && last.changed === changed) {
    last.text += text;
  } else {
    spans.push({ text, changed });
  }
}

/**
 * Intra-line word/token diff excluding leading indentation (oh-my-pi style)
 * so re-indented or paired replacement lines highlight only changed tokens.
 */
export function wordDiff(
  oldLine: string,
  newLine: string,
): { oldSpans: WordSpan[]; newSpans: WordSpan[] } {
  const oldLead = /^(\s*)/.exec(oldLine)?.[1] ?? '';
  const newLead = /^(\s*)/.exec(newLine)?.[1] ?? '';
  const oldBody = oldLine.slice(oldLead.length);
  const newBody = newLine.slice(newLead.length);

  if (oldLine.length > MAX_WORD_DIFF_LEN || newLine.length > MAX_WORD_DIFF_LEN) {
    return {
      oldSpans: [
        ...(oldLead ? [{ text: oldLead, changed: false }] : []),
        ...(oldBody ? [{ text: oldBody, changed: true }] : []),
      ],
      newSpans: [
        ...(newLead ? [{ text: newLead, changed: false }] : []),
        ...(newBody ? [{ text: newBody, changed: true }] : []),
      ],
    };
  }

  const oldToks = oldBody.match(/(\s+|\w+|[^\s\w]+)/g) ?? [];
  const newToks = newBody.match(/(\s+|\w+|[^\s\w]+)/g) ?? [];

  if (oldToks.length * newToks.length > MAX_WORD_DIFF_CELLS) {
    return {
      oldSpans: [
        ...(oldLead ? [{ text: oldLead, changed: false }] : []),
        ...(oldBody ? [{ text: oldBody, changed: true }] : []),
      ],
      newSpans: [
        ...(newLead ? [{ text: newLead, changed: false }] : []),
        ...(newBody ? [{ text: newBody, changed: true }] : []),
      ],
    };
  }

  const ops = editScript(oldToks, newToks);
  const oldSpans: WordSpan[] = oldLead ? [{ text: oldLead, changed: false }] : [];
  const newSpans: WordSpan[] = newLead ? [{ text: newLead, changed: false }] : [];
  let i = 0;
  let j = 0;
  for (const op of ops) {
    if (op === '=') {
      pushWordSpan(oldSpans, oldToks[i]!, false);
      pushWordSpan(newSpans, newToks[j]!, false);
      i++;
      j++;
    } else if (op === '-') {
      pushWordSpan(oldSpans, oldToks[i]!, true);
      i++;
    } else {
      pushWordSpan(newSpans, newToks[j]!, true);
      j++;
    }
  }
  return { oldSpans, newSpans };
}

/** Pair contiguous remove + add runs of equal length and attach wordDiff spans. */
export function annotateWordDiffs(rows: DiffRow[]): DiffRow[] {
  const out = rows.map((r) => ({ ...r }));
  let i = 0;
  while (i < out.length) {
    if (out[i]!.kind !== 'remove') {
      i++;
      continue;
    }
    const remStart = i;
    while (i < out.length && out[i]!.kind === 'remove') i++;
    const remEnd = i;
    const addStart = i;
    while (i < out.length && out[i]!.kind === 'add') i++;
    const addEnd = i;

    const remLen = remEnd - remStart;
    const addLen = addEnd - addStart;
    if (remLen > 0 && remLen === addLen && remLen <= 20) {
      for (let k = 0; k < remLen; k++) {
        const remRow = out[remStart + k] as Extract<DiffRow, { kind: 'add' | 'remove' }>;
        const addRow = out[addStart + k] as Extract<DiffRow, { kind: 'add' | 'remove' }>;
        const { oldSpans, newSpans } = wordDiff(remRow.text, addRow.text);
        remRow.spans = oldSpans;
        addRow.spans = newSpans;
      }
    }
  }
  return out;
}

const splitLines = (text: string): string[] => {
  if (text === '') return [];
  const lines = text.split('\n');
  if (lines[lines.length - 1] === '') lines.pop();
  return lines;
};

/** Longest-common-subsequence edit script; above the cell cap the whole
 *  block reads as replaced, which is still a correct diff. */
function editScript(a: string[], b: string[]): Array<'=' | '-' | '+'> {
  const n = a.length;
  const m = b.length;
  if (n * m > 4_000_000) {
    return [...Array(n).fill('-'), ...Array(m).fill('+')];
  }
  const table: Uint32Array[] = Array.from({ length: n + 1 }, () => new Uint32Array(m + 1));
  for (let i = n - 1; i >= 0; i--) {
    for (let j = m - 1; j >= 0; j--) {
      table[i]![j] = a[i] === b[j]
        ? table[i + 1]![j + 1]! + 1
        : Math.max(table[i + 1]![j]!, table[i]![j + 1]!);
    }
  }
  const ops: Array<'=' | '-' | '+'> = [];
  let i = 0;
  let j = 0;
  while (i < n && j < m) {
    if (a[i] === b[j]) { ops.push('='); i++; j++; }
    else if (table[i + 1]![j]! >= table[i]![j + 1]!) { ops.push('-'); i++; }
    else { ops.push('+'); j++; }
  }
  while (i++ < n) ops.push('-');
  while (j++ < m) ops.push('+');
  return ops;
}

/**
 * Diff `before` against `after`. `startLine` is the file line the
 * first line of `before` sits on (1 when unknown).
 */
export function lineDiff(before: string, after: string, startLine = 1, context = 3): LineDiff {
  const a = splitLines(before);
  const b = splitLines(after);
  const ops = editScript(a, b);
  const all: Array<Exclude<DiffRow, { kind: 'gap' }>> = [];
  let i = 0;
  let j = 0;
  let added = 0;
  let removed = 0;
  for (const op of ops) {
    if (op === '=') {
      all.push({ kind: 'context', text: a[i]!, oldNo: startLine + i, newNo: startLine + j });
      i++; j++;
    } else if (op === '-') {
      all.push({ kind: 'remove', text: a[i]!, oldNo: startLine + i });
      i++; removed++;
    } else {
      all.push({ kind: 'add', text: b[j]!, newNo: startLine + j });
      j++; added++;
    }
  }
  // Keep `context` unchanged lines around each change; fold the rest.
  const keep = new Array(all.length).fill(false);
  all.forEach((row, index) => {
    if (row.kind === 'context') return;
    for (let k = Math.max(0, index - context); k <= Math.min(all.length - 1, index + context); k++) keep[k] = true;
  });
  const rows: DiffRow[] = [];
  let folded = false;
  all.forEach((row, index) => {
    if (keep[index]) {
      rows.push(row);
      folded = false;
    } else if (!folded && rows.length > 0) {
      rows.push({ kind: 'gap' });
      folded = true;
    }
  });
  if (rows[rows.length - 1]?.kind === 'gap') rows.pop();
  return { rows: annotateWordDiffs(rows), added, removed };
}

/**
 * Rows of a unified-diff or `*** Begin Patch` body, coloured by their
 * first character. Line numbers come from `@@ -a,b +c,d @@` headers
 * when the patch has them.
 */
export function patchRows(patch: string): LineDiff {
  const rows: DiffRow[] = [];
  let added = 0;
  let removed = 0;
  let oldNo: number | undefined;
  let newNo: number | undefined;
  for (const line of patch.split('\n')) {
    const hunk = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(line);
    if (hunk) {
      if (rows.length) rows.push({ kind: 'gap' });
      oldNo = Number(hunk[1]);
      newNo = Number(hunk[2]);
      continue;
    }
    if (/^(\*\*\*|---|\+\+\+|diff |index |@@)/.test(line)) continue;
    if (line.startsWith('+')) {
      rows.push({ kind: 'add', text: line.slice(1), newNo });
      if (newNo !== undefined) newNo++;
      added++;
    } else if (line.startsWith('-')) {
      rows.push({ kind: 'remove', text: line.slice(1), oldNo });
      if (oldNo !== undefined) oldNo++;
      removed++;
    } else if (line.startsWith(' ')) {
      rows.push({ kind: 'context', text: line.slice(1), oldNo, newNo });
      if (oldNo !== undefined) oldNo++;
      if (newNo !== undefined) newNo++;
    }
  }
  return { rows: annotateWordDiffs(rows), added, removed };
}

export function changeSummary(added: number, removed: number): string {
  const part = (n: number, verb: string) => tr(`${verb} ${n} line${n === 1 ? '' : 's'}`, `${verb} ${n} 行`);
  if (added && removed) return `${part(added, tr('Added', '增加了'))}, ${part(removed, 'removed')}`;
  if (added) return part(added, tr('Added', '增加了'));
  if (removed) return part(removed, tr('Removed', '删除了'));
  return tr('No changes', '没有更改');
}
