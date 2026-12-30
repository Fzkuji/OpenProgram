/**
 * Pure diff enhancement utilities shared by `ReviewDiff` and `UnifiedDiff`:
 *
 * 1. Bounded intra-line word/token diffing for paired delete/add lines
 *    (strictly capped by line length, pair count, and DP cells so 80 KB
 *    minified / single-line files degrade cleanly in O(1) with zero jank).
 * 2. Hunk-aware syntax highlighting orchestration using a lazily loaded
 *    `code-highlighter` module (zero static `highlight.js` import here so
 *    `page_code_root` / `page_code_shell` stay untouched).
 * 3. Lossless linear merge of syntax token runs with word-diff highlight
 *    ranges so both render via pure React nodes (no `dangerouslySetInnerHTML`).
 */
import type { DiffLine } from "./unified-diff-parse.ts";

/** Lines longer than this skip intra-line word diff in O(1). */
export const MAX_WORD_DIFF_LINE_LEN = 500;
/** Maximum paired delete/add lines word-diffed in one diff view. */
export const MAX_WORD_DIFF_PAIRS = 250;
/** Maximum LCS DP table cells per pair (160 × 160). */
export const MAX_WORD_DIFF_DP_CELLS = 25_600;
/** Maximum total source characters syntax-highlighted per diff view. */
export const MAX_SYNTAX_HIGHLIGHT_CHARS = 100_000;
/** Maximum diff rows eligible for syntax highlighting. */
export const MAX_SYNTAX_HIGHLIGHT_LINES = 1_500;
/** Individual lines longer than this skip syntax highlighting (minified guard). */
export const MAX_SYNTAX_HIGHLIGHT_LINE_LEN = 1_000;

export interface TextRange {
  start: number;
  end: number;
}

export interface SyntaxRun {
  text: string;
  className?: string;
}

export interface DiffLineSegment {
  text: string;
  className?: string;
  changed?: boolean;
}

export interface CodeHighlighterLike {
  extToHljsLang: (path: string) => string | null;
  highlightCodeLines: (content: string, path: string) => string[] | null;
}

const SUPPORTED_EXTS = new Set([
  "sh", "bash", "zsh", "fish",
  "c", "h", "cc", "cpp", "cxx", "hpp", "hxx",
  "css", "scss", "less",
  "diff", "patch",
  "go",
  "ini", "cfg", "conf", "toml", "properties", "env",
  "java",
  "js", "jsx", "mjs", "cjs",
  "json", "jsonl", "ndjson", "ipynb",
  "kt", "kts",
  "tex", "bib", "sty", "cls",
  "lua",
  "md", "markdown", "mdx",
  "php",
  "py",
  "r", "rmd",
  "rb",
  "rs",
  "sql",
  "swift",
  "ts", "tsx",
  "html", "htm", "xml", "svg", "vue", "svelte", "astro",
  "yaml", "yml",
]);

const SUPPORTED_BASENAMES = new Set(["Dockerfile", "Makefile", "Gemfile", "Rakefile"]);

/** Lightweight pre-check matching `lib/documents/code-highlighter.ts` so we do
 *  not dynamically import `highlight.js` for plain-text or unknown extensions. */
export function canSyntaxHighlightPath(path: string | null | undefined): boolean {
  if (!path) return false;
  const base = path.replace(/\\/g, "/").split("/").pop() ?? "";
  if (SUPPORTED_BASENAMES.has(base)) return true;
  const dot = base.lastIndexOf(".");
  if (dot <= 0) return false;
  return SUPPORTED_EXTS.has(base.slice(dot + 1).toLowerCase());
}

const HEADER_SCAN_LIMIT = 16;

function cleanDiffHeaderPath(raw: string): string | null {
  const cleaned = raw
    .split("\t")[0]
    .replace(/\s+\[(?:base-to-index|index-to-worktree)\]$/, "")
    .trim()
    .replace(/^"(.*)"$/, "$1");
  if (!cleaned || cleaned === "/dev/null") return null;
  return cleaned.replace(/^[ab]\//, "");
}

/** Infer a file path from unified-diff `+++`/`---`/`diff --git` headers when
 *  the caller did not pass `filePath` explicitly. Scans at most 16 lines. */
export function inferDiffFilePath(diff: string): string | null {
  if (!diff) return null;
  let fallback: string | null = null;
  let pos = 0;
  for (let seen = 0; seen < HEADER_SCAN_LIMIT && pos < diff.length; seen += 1) {
    const nl = diff.indexOf("\n", pos);
    const line = nl === -1 ? diff.slice(pos) : diff.slice(pos, nl);
    pos = nl === -1 ? diff.length : nl + 1;
    if (line.startsWith("+++ ")) {
      const candidate = cleanDiffHeaderPath(line.slice(4));
      if (candidate) return candidate;
    } else if (line.startsWith("--- ") && !fallback) {
      fallback = cleanDiffHeaderPath(line.slice(4));
    } else if (line.startsWith("diff --git ") && !fallback) {
      const match = /^diff --git (?:a\/)?(\S+) (?:b\/)?(\S+)/.exec(line);
      if (match) fallback = cleanDiffHeaderPath(match[2]) ?? cleanDiffHeaderPath(match[1]);
    } else if (line.startsWith("@@ ")) {
      break;
    }
  }
  return fallback;
}

interface WordToken {
  text: string;
  start: number;
  end: number;
  isWs: boolean;
}

const WORD_TOKEN_RE = /[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}]|[\p{L}\p{N}_$]+|[ \t]+|./gu;

function tokenizeForWordDiff(line: string): WordToken[] {
  const tokens: WordToken[] = [];
  WORD_TOKEN_RE.lastIndex = 0;
  let match: RegExpExecArray | null;
  while ((match = WORD_TOKEN_RE.exec(line)) !== null) {
    const text = match[0];
    const start = match.index;
    tokens.push({
      text,
      start,
      end: start + text.length,
      isWs: text[0] === " " || text[0] === "\t",
    });
  }
  return tokens;
}

function collectUnmatchedRanges(tokens: readonly WordToken[], matched: Uint8Array): TextRange[] {
  const ranges: TextRange[] = [];
  for (let i = 0; i < tokens.length; i += 1) {
    if (matched[i]) continue;
    const token = tokens[i];
    const prev = ranges[ranges.length - 1];
    if (prev && prev.end === token.start) prev.end = token.end;
    else ranges.push({ start: token.start, end: token.end });
  }
  return ranges;
}

/**
 * Compute bounded intra-line changed character ranges for one paired old/new
 * line. Returns `null` when lines are identical, exceed `MAX_WORD_DIFF_LINE_LEN`,
 * or are too dissimilar for intra-line marks to be helpful.
 */
export function computeWordDiffRanges(
  oldText: string,
  newText: string,
): { oldRanges: TextRange[]; newRanges: TextRange[] } | null {
  if (oldText === newText) return null;
  if (oldText.length > MAX_WORD_DIFF_LINE_LEN || newText.length > MAX_WORD_DIFF_LINE_LEN) {
    return null;
  }

  const oldTokens = tokenizeForWordDiff(oldText);
  const newTokens = tokenizeForWordDiff(newText);
  if (oldTokens.length === 0 || newTokens.length === 0) return null;

  let prefix = 0;
  const minLen = Math.min(oldTokens.length, newTokens.length);
  while (prefix < minLen && oldTokens[prefix].text === newTokens[prefix].text) {
    prefix += 1;
  }

  let oldEnd = oldTokens.length;
  let newEnd = newTokens.length;
  while (
    oldEnd > prefix
    && newEnd > prefix
    && oldTokens[oldEnd - 1].text === newTokens[newEnd - 1].text
  ) {
    oldEnd -= 1;
    newEnd -= 1;
  }

  const oldMatched = new Uint8Array(oldTokens.length);
  const newMatched = new Uint8Array(newTokens.length);
  for (let i = 0; i < prefix; i += 1) {
    oldMatched[i] = 1;
    newMatched[i] = 1;
  }
  for (let i = oldEnd; i < oldTokens.length; i += 1) oldMatched[i] = 1;
  for (let i = newEnd; i < newTokens.length; i += 1) newMatched[i] = 1;

  const m = oldEnd - prefix;
  const n = newEnd - prefix;
  if (m > 0 && n > 0 && m * n <= MAX_WORD_DIFF_DP_CELLS) {
    const stride = n + 1;
    const dp = new Uint16Array((m + 1) * stride);
    for (let i = m - 1; i >= 0; i -= 1) {
      const a = oldTokens[prefix + i].text;
      const rowOff = i * stride;
      const nextRowOff = (i + 1) * stride;
      for (let j = n - 1; j >= 0; j -= 1) {
        if (a === newTokens[prefix + j].text) {
          dp[rowOff + j] = dp[nextRowOff + j + 1] + 1;
        } else {
          const down = dp[nextRowOff + j];
          const right = dp[rowOff + j + 1];
          dp[rowOff + j] = down >= right ? down : right;
        }
      }
    }
    let i = 0;
    let j = 0;
    while (i < m && j < n) {
      if (oldTokens[prefix + i].text === newTokens[prefix + j].text) {
        oldMatched[prefix + i] = 1;
        newMatched[prefix + j] = 1;
        i += 1;
        j += 1;
      } else if (dp[(i + 1) * stride + j] >= dp[i * stride + j + 1]) {
        i += 1;
      } else {
        j += 1;
      }
    }
  }

  let oldNonWs = 0;
  let newNonWs = 0;
  let matchedNonWs = 0;
  for (let i = 0; i < oldTokens.length; i += 1) {
    const tok = oldTokens[i];
    if (!tok.isWs) {
      oldNonWs += tok.text.length;
      if (oldMatched[i]) matchedNonWs += tok.text.length;
    }
  }
  for (let i = 0; i < newTokens.length; i += 1) {
    if (!newTokens[i].isWs) newNonWs += newTokens[i].text.length;
  }

  const maxNonWs = Math.max(oldNonWs, newNonWs);
  if (maxNonWs === 0) return null;

  const whitespaceOnlyEdit = oldText.trim() === newText.trim() && oldText.trim().length > 0;
  if (!whitespaceOnlyEdit) {
    const ratio = matchedNonWs / maxNonWs;
    if (ratio < 0.3 || (maxNonWs >= 6 && matchedNonWs < 2)) return null;
  }

  const oldRanges = collectUnmatchedRanges(oldTokens, oldMatched);
  const newRanges = collectUnmatchedRanges(newTokens, newMatched);
  if (oldRanges.length === 0 && newRanges.length === 0) return null;
  return { oldRanges, newRanges };
}

function quickLineSimilarity(a: string, b: string): number {
  if (!a || !b || a.length > MAX_WORD_DIFF_LINE_LEN || b.length > MAX_WORD_DIFF_LINE_LEN) return 0;
  if (a === b) return 1;
  const maxLen = Math.max(a.length, b.length);
  let prefix = 0;
  const minLen = Math.min(a.length, b.length);
  while (prefix < minLen && a.charCodeAt(prefix) === b.charCodeAt(prefix)) prefix += 1;
  let suffix = 0;
  while (
    suffix < minLen - prefix
    && a.charCodeAt(a.length - 1 - suffix) === b.charCodeAt(b.length - 1 - suffix)
  ) {
    suffix += 1;
  }
  const edgeScore = (prefix + suffix) / maxLen;
  if (edgeScore >= 0.45) return edgeScore;
  const tokensA = new Set(a.match(/[\p{L}\p{N}_$]+/gu) ?? []);
  if (tokensA.size === 0) return edgeScore;
  const tokensB = b.match(/[\p{L}\p{N}_$]+/gu) ?? [];
  let hits = 0;
  for (const tok of tokensB) if (tokensA.has(tok)) hits += 1;
  const tokenScore = hits / Math.max(tokensA.size, tokensB.length, 1);
  return Math.max(edgeScore, tokenScore);
}

/**
 * Pair contiguous `del` + `add` runs across unified diff rows and return a map
 * from row index to changed character ranges within `row.text.slice(1)`.
 */
export function computeDiffWordHighlights(
  rows: readonly Pick<DiffLine, "kind" | "text">[],
): Map<number, TextRange[]> {
  const highlights = new Map<number, TextRange[]>();
  let dels: number[] = [];
  let adds: number[] = [];
  let pairsDone = 0;

  const recordPair = (delRowIndex: number, addRowIndex: number) => {
    if (pairsDone >= MAX_WORD_DIFF_PAIRS) return;
    pairsDone += 1;
    const diffed = computeWordDiffRanges(
      rows[delRowIndex].text.slice(1),
      rows[addRowIndex].text.slice(1),
    );
    if (!diffed) return;
    if (diffed.oldRanges.length > 0) highlights.set(delRowIndex, diffed.oldRanges);
    if (diffed.newRanges.length > 0) highlights.set(addRowIndex, diffed.newRanges);
  };

  const flush = () => {
    if (dels.length > 0 && adds.length > 0 && pairsDone < MAX_WORD_DIFF_PAIRS) {
      if (dels.length === adds.length) {
        for (let k = 0; k < dels.length && pairsDone < MAX_WORD_DIFF_PAIRS; k += 1) {
          recordPair(dels[k], adds[k]);
        }
      } else if (dels.length * adds.length <= 64) {
        // Monotone best-match pairing for small uneven blocks (e.g. 1 del + 2 adds).
        let nextAddPos = 0;
        for (let d = 0; d < dels.length && nextAddPos < adds.length && pairsDone < MAX_WORD_DIFF_PAIRS; d += 1) {
          const delText = rows[dels[d]].text.slice(1);
          let bestPos = -1;
          let bestScore = 0.25;
          for (let a = nextAddPos; a < adds.length; a += 1) {
            const score = quickLineSimilarity(delText, rows[adds[a]].text.slice(1));
            if (score > bestScore) {
              bestScore = score;
              bestPos = a;
            }
          }
          if (bestPos >= 0) {
            recordPair(dels[d], adds[bestPos]);
            nextAddPos = bestPos + 1;
          }
        }
      } else {
        const count = Math.min(dels.length, adds.length);
        for (let k = 0; k < count && pairsDone < MAX_WORD_DIFF_PAIRS; k += 1) {
          recordPair(dels[k], adds[k]);
        }
      }
    }
    dels = [];
    adds = [];
  };

  for (let i = 0; i < rows.length; i += 1) {
    const row = rows[i];
    if (row.kind === "del") {
      if (adds.length > 0) flush();
      dels.push(i);
    } else if (row.kind === "add") {
      adds.push(i);
    } else if (row.kind === "meta" && row.text.startsWith("\\")) {
      // "\ No newline at end of file" sits between EOF del and add lines.
      continue;
    } else {
      flush();
    }
  }
  flush();
  return highlights;
}

function decodeHtmlEntities(text: string): string {
  if (!text.includes("&")) return text;
  return text
    .replace(/&#x27;|&#39;/g, "'")
    .replace(/&quot;/g, '"')
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&amp;/g, "&");
}

/** Parse one line of balanced `highlight.js` HTML into plain text runs with
 *  their active `.hljs-*` class stack (zero `dangerouslySetInnerHTML`). */
export function parseHljsHtmlToRuns(html: string): SyntaxRun[] {
  if (!html) return [];
  const runs: SyntaxRun[] = [];
  const stack: string[] = [];
  let pos = 0;

  const pushText = (raw: string) => {
    if (!raw) return;
    const text = decodeHtmlEntities(raw);
    if (!text) return;
    const className = stack.length > 0 ? stack.join(" ") : undefined;
    const prev = runs[runs.length - 1];
    if (prev && prev.className === className) prev.text += text;
    else runs.push(className ? { text, className } : { text });
  };

  while (pos < html.length) {
    const lt = html.indexOf("<", pos);
    if (lt === -1) {
      pushText(html.slice(pos));
      break;
    }
    if (lt > pos) pushText(html.slice(pos, lt));
    const gt = html.indexOf(">", lt + 1);
    if (gt === -1) {
      pushText(html.slice(lt));
      break;
    }
    const tag = html.slice(lt + 1, gt);
    if (tag.startsWith("/")) {
      if (stack.length > 0) stack.pop();
    } else if (tag.startsWith("span")) {
      const clsMatch = /\bclass=(?:"([^"]*)"|'([^']*)')/.exec(tag);
      stack.push(clsMatch ? (clsMatch[1] ?? clsMatch[2] ?? "") : "");
    }
    pos = gt + 1;
  }
  return runs;
}

function runsTextLength(runs: readonly SyntaxRun[]): number {
  let total = 0;
  for (const run of runs) total += run.text.length;
  return total;
}

/**
 * Highlight unified-diff rows per hunk (separately for old-side `ctx+del` and
 * new-side `ctx+add` so multi-line comments and strings stay coherent across
 * edits without one side corrupting the other). Strictly bounded by row count,
 * line length, and total character budget.
 */
export function highlightDiffRows(
  rows: readonly Pick<DiffLine, "kind" | "text">[],
  filePath: string,
  highlighter: CodeHighlighterLike,
): Map<number, SyntaxRun[]> | null {
  if (!filePath || rows.length === 0 || rows.length > MAX_SYNTAX_HIGHLIGHT_LINES) return null;
  if (!highlighter.extToHljsLang(filePath)) return null;

  type SideEntry = { rowIndex: number; kind: DiffLine["kind"]; text: string; skip: boolean };
  const hunks: Array<{ oldSide: SideEntry[]; newSide: SideEntry[]; hasDel: boolean; hasNew: boolean }> = [];
  let current: { oldSide: SideEntry[]; newSide: SideEntry[]; hasDel: boolean; hasNew: boolean } | null = null;
  let budget = MAX_SYNTAX_HIGHLIGHT_CHARS;

  const ensureHunk = () => {
    if (!current) {
      current = { oldSide: [], newSide: [], hasDel: false, hasNew: false };
      hunks.push(current);
    }
    return current;
  };

  for (let i = 0; i < rows.length; i += 1) {
    const row = rows[i];
    if (row.kind === "hunk") {
      current = null;
      continue;
    }
    if (row.kind === "meta") continue;
    const hunk = ensureHunk();
    const text = row.text.slice(1);
    const overLine = text.length > MAX_SYNTAX_HIGHLIGHT_LINE_LEN;
    const overBudget = !overLine && text.length > budget;
    const skip = overLine || overBudget;
    if (!skip) budget -= text.length;

    const entry: SideEntry = { rowIndex: i, kind: row.kind, text, skip };
    if (row.kind === "del") {
      hunk.oldSide.push(entry);
      if (!skip) hunk.hasDel = true;
    } else if (row.kind === "add") {
      hunk.newSide.push(entry);
      if (!skip) hunk.hasNew = true;
    } else {
      hunk.oldSide.push(entry);
      hunk.newSide.push(entry);
      if (!skip) hunk.hasNew = true;
    }
  }

  const result = new Map<number, SyntaxRun[]>();
  const highlightSide = (side: SideEntry[], assignKinds: ReadonlySet<DiffLine["kind"]>) => {
    if (side.length === 0) return;
    const joined = side.map((entry) => (entry.skip ? "" : entry.text)).join("\n");
    const lines = highlighter.highlightCodeLines(joined, filePath);
    if (!lines) return;
    while (lines.length < side.length) lines.push("");
    for (let i = 0; i < side.length; i += 1) {
      const entry = side[i];
      if (entry.skip || !assignKinds.has(entry.kind)) continue;
      const html = lines[i];
      if (html === undefined) continue;
      const runs = parseHljsHtmlToRuns(html);
      if (runsTextLength(runs) === entry.text.length) {
        result.set(entry.rowIndex, runs);
      }
    }
  };

  const DEL_ONLY = new Set<DiffLine["kind"]>(["del"]);
  const NEW_AND_CTX = new Set<DiffLine["kind"]>(["add", "ctx"]);

  for (const hunk of hunks) {
    if (hunk.hasDel) highlightSide(hunk.oldSide, DEL_ONLY);
    if (hunk.hasNew) highlightSide(hunk.newSide, NEW_AND_CTX);
  }
  return result.size > 0 ? result : null;
}

/**
 * Lossless linear merge of syntax-highlighted runs and intra-line changed
 * character ranges. Preserves exact original text and character offsets.
 */
export function mergeSyntaxAndWordDiff(
  code: string,
  syntaxRuns: readonly SyntaxRun[] | undefined,
  changedRanges: readonly TextRange[] | undefined,
): DiffLineSegment[] {
  if (!code) return [];
  const baseRuns: readonly SyntaxRun[] = syntaxRuns && syntaxRuns.length > 0 ? syntaxRuns : [{ text: code }];
  if (!changedRanges || changedRanges.length === 0) {
    return baseRuns.map((run) => (run.className ? { text: run.text, className: run.className } : { text: run.text }));
  }

  const merged: DiffLineSegment[] = [];
  let offset = 0;
  let rangeIdx = 0;

  for (const run of baseRuns) {
    const runStart = offset;
    const runEnd = offset + run.text.length;
    let cursor = runStart;

    while (rangeIdx < changedRanges.length && changedRanges[rangeIdx].end <= runStart) {
      rangeIdx += 1;
    }

    let r = rangeIdx;
    while (cursor < runEnd && r < changedRanges.length) {
      const range = changedRanges[r];
      if (range.start >= runEnd) break;
      if (range.start > cursor) {
        const piece = run.text.slice(cursor - runStart, range.start - runStart);
        merged.push(run.className ? { text: piece, className: run.className } : { text: piece });
        cursor = range.start;
      }
      const cutEnd = Math.min(runEnd, range.end);
      if (cutEnd > cursor) {
        const piece = run.text.slice(cursor - runStart, cutEnd - runStart);
        merged.push(
          run.className
            ? { text: piece, className: run.className, changed: true }
            : { text: piece, changed: true },
        );
        cursor = cutEnd;
      }
      if (range.end <= runEnd) r += 1;
      else break;
    }

    if (cursor < runEnd) {
      const piece = run.text.slice(cursor - runStart);
      merged.push(run.className ? { text: piece, className: run.className } : { text: piece });
    }
    offset = runEnd;
  }
  return merged;
}
