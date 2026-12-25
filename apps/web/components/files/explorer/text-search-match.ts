/** Where a line matches a text search, for its highlight in the results. The Worker decides which lines match. */

import type { TextSearchFile } from "./use-text-search";

export interface TextSearchOptions { regex: boolean; matchCase: boolean }

/** A repeated group that repeats inside: JavaScript can take minutes to give up on one, ripgrep does not. */
const NESTED_REPETITION = /\((?:[^()\\]|\\.)*[+*}](?:[^()\\]|\\.)*\)\s*[+*{]/;
const MAX_RANGES = 20;

/** The matching parts of ``line`` as ``[start, end]``; none for a pattern that JavaScript reads in another way. */
export function matchRanges(line: string, query: string, { regex, matchCase }: TextSearchOptions): [number, number][] {
  if (!query || regex && NESTED_REPETITION.test(query)) return [];
  let pattern: RegExp;
  try {
    pattern = new RegExp(regex ? query : query.replace(/[.*+?^${}()|[\]\\/]/g, "\\$&"), matchCase ? "gu" : "giu");
  } catch {
    return [];
  }
  const ranges: [number, number][] = [];
  for (let match = pattern.exec(line); match && ranges.length < MAX_RANGES; match = pattern.exec(line)) {
    if (match[0]) ranges.push([match.index, match.index + match[0].length]);
    else pattern.lastIndex += 1;
  }
  return ranges;
}

const BEFORE = 24;

/** ``line`` in pieces for one narrow row: without its indentation, and cut before a first match far to the right. */
export function matchPieces(line: string, ranges: [number, number][]): { text: string; match: boolean }[] {
  const indent = line.length - line.trimStart().length;
  const first = ranges[0]?.[0] ?? indent;
  const from = first > indent + BEFORE * 2 ? first - BEFORE : Math.min(indent, first);
  const pieces: { text: string; match: boolean }[] = [];
  if (from > indent) pieces.push({ text: "…", match: false });
  let at = from;
  for (const [start, end] of ranges) {
    if (start > at) pieces.push({ text: line.slice(at, start), match: false });
    pieces.push({ text: line.slice(start, end), match: true });
    at = end;
  }
  if (at < line.length) pieces.push({ text: line.slice(at), match: false });
  return pieces;
}

/** The line at a position in the whole list, files after one another. */
export function lineAt(files: TextSearchFile[], index: number): { path: string; line: number } | null {
  for (const file of files) {
    if (index < file.lines.length) return { path: file.path, line: file.lines[index].line };
    index -= file.lines.length;
  }
  return null;
}
