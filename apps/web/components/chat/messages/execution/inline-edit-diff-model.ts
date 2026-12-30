/**
 * Pure inline-diff builder for file-editing tool cards (`edit`, `write`, `apply_patch`).
 *
 * Converts the structured call arguments / result payloads already carried on
 * an `AssistantBlock` into bounded unified-diff sections consumable by the
 * shared `UnifiedDiff` renderer (`../turn-files/unified-diff.tsx`).
 *
 * Plain TypeScript with zero React/DOM/`@/` dependencies so unit tests can
 * load it directly and `execution-strip.tsx` can keep it strictly on-demand.
 */
import type { AssistantBlock } from "../../../../lib/chat/transcript/model/rows.ts";
import { parseUnifiedDiff } from "../turn-files/unified-diff-parse.ts";
import { parseToolArgs, unwrapToolSearch } from "./tool-presentation.ts";

/** Visible rows shown before the inline "Show all" toggle expands a section. */
export const INLINE_DIFF_PREVIEW_LINES = 120;
/** Hard row ceiling rendered inline to keep DOM & layout fast on huge files. */
export const INLINE_DIFF_HARD_LINE_CAP = 600;
/** Character ceiling per diff payload before truncating input safely. */
export const INLINE_DIFF_MAX_CHARS = 64_000;
/** Surrounding unchanged lines included around each edit hunk (`git diff -U3`). */
export const INLINE_DIFF_CONTEXT_LINES = 3;
/** Max `oldLines * newLines` DP cells before falling back to a replace hunk. */
export const INLINE_DIFF_LCS_CELL_CAP = 120_000;

export type InlineDiffOp = "edit" | "create" | "write" | "delete" | "rename";

export interface InlineDiffSection {
  /** Target file path from tool args or patch header (may be empty if unnamed). */
  path: string;
  /** Destination path when `*** Move to:` renames the file. */
  moveTo?: string;
  op: InlineDiffOp;
  /** Unified-diff text for `UnifiedDiff` (empty string for delete-only sections). */
  diff: string;
  /** True when hunk line numbers match actual file line numbers. */
  numbered: boolean;
  /** Lines added in this section (null when unknown, e.g. delete). */
  added: number | null;
  /** Lines removed in this section (null when unknown, e.g. full-file overwrite). */
  removed: number | null;
  /** AST symbol scope when `edit(symbol=...)` was used. */
  symbol?: string;
  /** Replacement count when `edit(replace_all=true)` matched multiple times. */
  replacements?: number;
  /** Total diff lines in this section before hard-cap truncation. */
  totalLines: number;
  /** Rendered diff lines present in `diff` (excluding file metadata headers). */
  renderedLines: number;
  /** True when truncated to stay within `INLINE_DIFF_HARD_LINE_CAP` / `INLINE_DIFF_MAX_CHARS`. */
  capped: boolean;
}

export interface InlineEditDiff {
  tool: "edit" | "write" | "apply_patch";
  sections: InlineDiffSection[];
  /** Total added lines across sections (null if any section is unknown or none). */
  added: number | null;
  /** Total removed lines across sections (null if any section is unknown or none). */
  removed: number | null;
  /** Total diff lines across sections before preview/hard truncation. */
  totalLines: number;
  /** True if any section was hard-capped for responsiveness. */
  capped: boolean;
  /** Present when the call has not applied cleanly ("not_applied" | "pending"). */
  statusNote?: "not_applied" | "pending";
}

type Args = Record<string, unknown>;
type DiffOp = { kind: "eq" | "del" | "add"; text: string };

const FILE_HEADER_LINE = /^(?:---|\+\+\+|diff |index |new file mode|deleted file mode|old mode|new mode|similarity index|rename from|rename to)/;
const STANDARD_HUNK = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$/;
const PATCH_SECTION_HEADER = /^\*\*\* (Add|Update|Delete) File: (.+)$/;
const AST_SYMBOL_LINES = /\(AST symbol ([^\s)]+) lines (\d+)-(\d+)\)/;
const REPLACEMENTS_RE = /\((\d+) replacements?\)/;

function str(v: unknown): string | undefined {
  return typeof v === "string" && v.trim() ? v.trim() : undefined;
}

function pickPath(args: Args): string {
  for (const key of ["file_path", "path", "filename", "file", "notebook_path"]) {
    const v = str(args[key]);
    if (v) return v;
  }
  return "";
}

function splitLines(text: string): string[] {
  if (!text) return [];
  const normalized = text.replace(/\r\n/g, "\n");
  const lines = normalized.split("\n");
  if (normalized.endsWith("\n")) lines.pop();
  return lines;
}

/** Count visible diff rows (hunk/add/del/ctx + non-header meta). */
export function countRenderedDiffRows(diff: string, hideFileHeaders = true): number {
  if (!diff) return 0;
  const rows = parseUnifiedDiff(diff);
  if (!hideFileHeaders) return rows.length;
  let count = 0;
  for (const row of rows) {
    if (row.kind !== "meta" || !FILE_HEADER_LINE.test(row.text)) count += 1;
  }
  return count;
}

function capDiffLines(lines: string[], maxLines: number, maxChars: number): {
  kept: string[];
  capped: boolean;
} {
  const kept: string[] = [];
  let chars = 0;
  let capped = false;
  for (const line of lines) {
    if (kept.length >= maxLines) {
      capped = true;
      break;
    }
    const separator = kept.length > 0 ? 1 : 0;
    const remaining = maxChars - chars - separator;
    if (line.length <= remaining) {
      kept.push(line);
      chars += separator + line.length;
      continue;
    }
    // Truncate an oversized line cleanly so a single-line >64KB file still
    // renders bounded body content instead of a bare `@@` hunk header.
    const hasBody = kept.some((entry) => !entry.startsWith("@@"));
    if (!hasBody || remaining >= 64) {
      if (remaining >= 2) {
        kept.push(`${line.slice(0, remaining - 1)}…`);
      } else if (kept.length === 0) {
        kept.push(`${line.slice(0, Math.max(1, maxChars - 1))}…`);
      }
    }
    capped = true;
    break;
  }
  return { kept, capped };
}

function computeEditOps(oldLines: string[], newLines: string[]): DiffOp[] {
  let prefix = 0;
  while (prefix < oldLines.length && prefix < newLines.length && oldLines[prefix] === newLines[prefix]) {
    prefix += 1;
  }
  let oldEnd = oldLines.length;
  let newEnd = newLines.length;
  while (oldEnd > prefix && newEnd > prefix && oldLines[oldEnd - 1] === newLines[newEnd - 1]) {
    oldEnd -= 1;
    newEnd -= 1;
  }

  const ops: DiffOp[] = [];
  for (let i = 0; i < prefix; i += 1) ops.push({ kind: "eq", text: oldLines[i] });

  const midOld = oldLines.slice(prefix, oldEnd);
  const midNew = newLines.slice(prefix, newEnd);
  if (midOld.length === 0) {
    for (const line of midNew) ops.push({ kind: "add", text: line });
  } else if (midNew.length === 0) {
    for (const line of midOld) ops.push({ kind: "del", text: line });
  } else if (midOld.length * midNew.length <= INLINE_DIFF_LCS_CELL_CAP) {
    const m = midOld.length;
    const n = midNew.length;
    const stride = n + 1;
    const dp = new Uint32Array((m + 1) * stride);
    for (let i = m - 1; i >= 0; i -= 1) {
      const row = i * stride;
      const next = (i + 1) * stride;
      for (let j = n - 1; j >= 0; j -= 1) {
        dp[row + j] = midOld[i] === midNew[j]
          ? dp[next + j + 1] + 1
          : Math.max(dp[next + j], dp[row + j + 1]);
      }
    }
    let i = 0;
    let j = 0;
    while (i < m && j < n) {
      if (midOld[i] === midNew[j]) {
        ops.push({ kind: "eq", text: midOld[i] });
        i += 1;
        j += 1;
      } else if (dp[(i + 1) * stride + j] >= dp[i * stride + j + 1]) {
        ops.push({ kind: "del", text: midOld[i] });
        i += 1;
      } else {
        ops.push({ kind: "add", text: midNew[j] });
        j += 1;
      }
    }
    while (i < m) ops.push({ kind: "del", text: midOld[i++] });
    while (j < n) ops.push({ kind: "add", text: midNew[j++] });
  } else {
    for (const line of midOld) ops.push({ kind: "del", text: line });
    for (const line of midNew) ops.push({ kind: "add", text: line });
  }

  for (let i = oldEnd; i < oldLines.length; i += 1) ops.push({ kind: "eq", text: oldLines[i] });
  return ops;
}

export interface BuildUnifiedDiffOptions {
  contextLines?: number;
  startLine?: number;
  hunkContext?: string;
  maxLines?: number;
  maxChars?: number;
}

export interface BuiltUnifiedDiff {
  diff: string;
  added: number;
  removed: number;
  totalLines: number;
  renderedLines: number;
  capped: boolean;
}

/**
 * Compute a unified diff with context hunks from `before` → `after`.
 * Returns `null` when both inputs are identical or empty.
 */
export function buildUnifiedDiffFromStrings(
  before: string,
  after: string,
  options: BuildUnifiedDiffOptions = {},
): BuiltUnifiedDiff | null {
  if (before === after) return null;
  const oldLines = splitLines(before);
  const newLines = splitLines(after);
  if (oldLines.length === 0 && newLines.length === 0) return null;

  const contextLines = Math.max(0, options.contextLines ?? INLINE_DIFF_CONTEXT_LINES);
  const startLine = Math.max(1, options.startLine ?? 1);
  const maxLines = Math.max(1, options.maxLines ?? INLINE_DIFF_HARD_LINE_CAP);
  const maxChars = Math.max(256, options.maxChars ?? INLINE_DIFF_MAX_CHARS);
  const ops = computeEditOps(oldLines, newLines);

  let added = 0;
  let removed = 0;
  const changedIndices: number[] = [];
  for (let idx = 0; idx < ops.length; idx += 1) {
    if (ops[idx].kind === "add") { added += 1; changedIndices.push(idx); }
    else if (ops[idx].kind === "del") { removed += 1; changedIndices.push(idx); }
  }
  if (changedIndices.length === 0) return null;

  // Group changed op indices into contiguous hunks with surrounding context.
  const ranges: Array<[number, number]> = [];
  for (const idx of changedIndices) {
    const start = Math.max(0, idx - contextLines);
    const end = Math.min(ops.length - 1, idx + contextLines);
    const prev = ranges[ranges.length - 1];
    if (prev && start <= prev[1] + 1) {
      prev[1] = Math.max(prev[1], end);
    } else {
      ranges.push([start, end]);
    }
  }

  // Track exact old/new line numbers at every op index.
  const oldPos = new Array<number>(ops.length + 1);
  const newPos = new Array<number>(ops.length + 1);
  let curOld = startLine;
  let curNew = startLine;
  for (let i = 0; i < ops.length; i += 1) {
    oldPos[i] = curOld;
    newPos[i] = curNew;
    if (ops[i].kind !== "add") curOld += 1;
    if (ops[i].kind !== "del") curNew += 1;
  }
  oldPos[ops.length] = curOld;
  newPos[ops.length] = curNew;

  const allLines: string[] = [];
  const label = options.hunkContext ? ` ${options.hunkContext}` : "";
  for (const [hStart, hEnd] of ranges) {
    let oldCount = 0;
    let newCount = 0;
    const body: string[] = [];
    for (let i = hStart; i <= hEnd; i += 1) {
      const op = ops[i];
      if (op.kind === "eq") {
        oldCount += 1;
        newCount += 1;
        body.push(` ${op.text}`);
      } else if (op.kind === "del") {
        oldCount += 1;
        body.push(`-${op.text}`);
      } else {
        newCount += 1;
        body.push(`+${op.text}`);
      }
    }
    const hunkOldStart = oldCount === 0 ? Math.max(0, oldPos[hStart] - 1) : oldPos[hStart];
    const hunkNewStart = newCount === 0 ? Math.max(0, newPos[hStart] - 1) : newPos[hStart];
    allLines.push(`@@ -${hunkOldStart},${oldCount} +${hunkNewStart},${newCount} @@${label}`);
    allLines.push(...body);
  }

  const { kept, capped } = capDiffLines(allLines, maxLines, maxChars);
  const diff = kept.join("\n");
  return {
    diff,
    added,
    removed,
    totalLines: allLines.length,
    renderedLines: kept.length,
    capped,
  };
}

/** Check whether arbitrary text looks like a standard unified diff (with @@ hunks). */
function looksLikeUnifiedDiff(text: string): boolean {
  if (!text || !text.includes("@@")) return false;
  return /^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@/m.test(text);
}

/** Extract a unified diff string embedded in structured JSON or raw text. */
export function extractStructuredDiff(source: unknown): string | null {
  if (!source) return null;
  if (typeof source === "string") {
    const trimmed = source.trim();
    if (!trimmed) return null;
    if (looksLikeUnifiedDiff(trimmed)) return trimmed;
    if (trimmed.startsWith("{")) {
      try {
        return extractStructuredDiff(JSON.parse(trimmed));
      } catch {
        return null;
      }
    }
    return null;
  }
  if (typeof source === "object" && !Array.isArray(source)) {
    const obj = source as Record<string, unknown>;
    for (const key of ["unified_diff", "diff", "patch"]) {
      const value = obj[key];
      if (typeof value === "string" && looksLikeUnifiedDiff(value)) return value.trim();
    }
  }
  return null;
}

function stripDiffPathPrefix(raw: string): string {
  const cleaned = raw.trim().replace(/\t.*$/, "");
  if (cleaned === "/dev/null") return "";
  return cleaned.replace(/^[ab]\//, "");
}

function parseStandardUnifiedSections(
  diffText: string,
  fallbackPath: string,
): InlineDiffSection[] {
  const normalized = diffText.replace(/\r\n/g, "\n");
  const lines = normalized.split("\n");
  if (lines.length && lines[lines.length - 1] === "") lines.pop();

  // Split into per-file chunks at `diff --git` or standalone `--- ` + `+++ ` boundaries.
  const chunks: string[][] = [];
  let current: string[] = [];
  for (let i = 0; i < lines.length; i += 1) {
    const line = lines[i];
    const isGitHeader = line.startsWith("diff --git ");
    const isPairHeader = line.startsWith("--- ") && (lines[i + 1] ?? "").startsWith("+++ ")
      && current.some((existing) => STANDARD_HUNK.test(existing));
    if ((isGitHeader || isPairHeader) && current.length > 0) {
      chunks.push(current);
      current = [];
    }
    current.push(line);
  }
  if (current.length > 0) chunks.push(current);

  const sections: InlineDiffSection[] = [];
  for (const chunk of chunks) {
    let oldPath = "";
    let newPath = "";
    for (const line of chunk) {
      if (line.startsWith("--- ")) oldPath = stripDiffPathPrefix(line.slice(4));
      else if (line.startsWith("+++ ")) newPath = stripDiffPathPrefix(line.slice(4));
    }
    const rawText = chunk.join("\n");
    const parsed = parseUnifiedDiff(rawText);
    const visibleLines = parsed.filter((row) => row.kind !== "meta" || !FILE_HEADER_LINE.test(row.text));
    if (visibleLines.length === 0) continue;

    let added = 0;
    let removed = 0;
    for (const row of visibleLines) {
      if (row.kind === "add") added += 1;
      else if (row.kind === "del") removed += 1;
    }

    const op: InlineDiffOp = !oldPath && newPath
      ? "create"
      : oldPath && !newPath
        ? "delete"
        : oldPath && newPath && oldPath !== newPath
          ? "rename"
          : "edit";
    const path = op === "delete" || op === "rename" ? oldPath : (newPath || oldPath || fallbackPath);
    const moveTo = op === "rename" ? newPath : undefined;

    const rawVisible: string[] = [];
    for (const row of visibleLines) rawVisible.push(row.text);
    const { kept, capped } = capDiffLines(rawVisible, INLINE_DIFF_HARD_LINE_CAP, INLINE_DIFF_MAX_CHARS);
    const diff = kept.join("\n");

    sections.push({
      path,
      ...(moveTo ? { moveTo } : {}),
      op,
      diff,
      numbered: true,
      added,
      removed,
      totalLines: rawVisible.length,
      renderedLines: kept.length,
      capped,
    });
  }
  return sections;
}

/**
 * Normalize a Codex / OpenProgram `*** Update File:` hunk list into counted
 * `@@ -a,b +c,d @@` hunks so `parseUnifiedDiff` colours every `+`/`-`/` ` line
 * reliably even when hunks omit numeric ranges or delete lines starting with `---`.
 */
function buildPatchUpdateDiff(bodyLines: string[]): {
  diff: string;
  numbered: boolean;
  added: number;
  removed: number;
  totalLines: number;
  renderedLines: number;
  capped: boolean;
} | null {
  interface RawHunk {
    header: string;
    numbered: boolean;
    lines: string[];
  }
  const hunks: RawHunk[] = [];
  let current: RawHunk | null = null;

  for (const line of bodyLines) {
    if (line === "*** End of File") continue;
    if (line.startsWith("@@")) {
      const std = STANDARD_HUNK.exec(line);
      current = { header: line, numbered: Boolean(std), lines: [] };
      hunks.push(current);
      continue;
    }
    if (!current) {
      if (!line.trim()) continue;
      if (line.startsWith("+") || line.startsWith("-") || line.startsWith(" ")) {
        current = { header: "@@", numbered: false, lines: [] };
        hunks.push(current);
      } else {
        continue;
      }
    }
    if (line.startsWith("+") || line.startsWith("-") || line.startsWith(" ") || line.startsWith("\\")) {
      current.lines.push(line);
    } else if (line === "") {
      // Blank context line inside a patch hunk whose leading space was trimmed.
      current.lines.push(" ");
    }
  }

  if (hunks.length === 0) return null;

  let added = 0;
  let removed = 0;
  let allNumbered = true;
  const normalizedLines: string[] = [];

  for (const hunk of hunks) {
    if (hunk.lines.length === 0) continue;
    let oldCount = 0;
    let newCount = 0;
    for (const line of hunk.lines) {
      if (line.startsWith("\\")) continue;
      if (line.startsWith("+")) { newCount += 1; added += 1; }
      else if (line.startsWith("-")) { oldCount += 1; removed += 1; }
      else { oldCount += 1; newCount += 1; }
    }
    if (hunk.numbered) {
      normalizedLines.push(hunk.header);
    } else {
      allNumbered = false;
      const ctx = hunk.header.replace(/^@@\s*/, "").replace(/\s*@@$/, "").trim();
      const suffix = ctx ? ` ${ctx}` : "";
      normalizedLines.push(`@@ -1,${oldCount} +1,${newCount} @@${suffix}`);
    }
    normalizedLines.push(...hunk.lines);
  }

  if (normalizedLines.length === 0) return null;
  const { kept, capped } = capDiffLines(normalizedLines, INLINE_DIFF_HARD_LINE_CAP, INLINE_DIFF_MAX_CHARS);
  return {
    diff: kept.join("\n"),
    numbered: allNumbered,
    added,
    removed,
    totalLines: normalizedLines.length,
    renderedLines: kept.length,
    capped,
  };
}

function buildPatchAddDiff(bodyLines: string[]): {
  diff: string;
  added: number;
  totalLines: number;
  renderedLines: number;
  capped: boolean;
} | null {
  const clean = bodyLines.filter((line) => line !== "*** End of File");
  // Drop trailing blank lines after the final patch body line if empty section.
  while (clean.length > 0 && clean[clean.length - 1] === "") clean.pop();
  if (clean.length === 0) return null;

  const addedLines = clean.map((line) => (line.startsWith("+") ? line : `+${line}`));
  const allLines = [`@@ -0,0 +1,${addedLines.length} @@`, ...addedLines];
  const { kept, capped } = capDiffLines(allLines, INLINE_DIFF_HARD_LINE_CAP, INLINE_DIFF_MAX_CHARS);
  return {
    diff: kept.join("\n"),
    added: addedLines.length,
    totalLines: allLines.length,
    renderedLines: kept.length,
    capped,
  };
}

function parseApplyPatchSections(patchText: string): InlineDiffSection[] {
  const normalized = patchText.replace(/\r\n/g, "\n");
  const lines = normalized.split("\n");
  if (lines.length && lines[lines.length - 1] === "") lines.pop();

  interface RawSection {
    op: "add" | "update" | "delete";
    path: string;
    moveTo?: string;
    body: string[];
  }
  const rawSections: RawSection[] = [];
  let current: RawSection | null = null;

  for (const line of lines) {
    const trimmed = line.trim();
    if (trimmed === "*** Begin Patch" || trimmed === "*** End Patch") continue;
    const header = PATCH_SECTION_HEADER.exec(line);
    if (header) {
      current = {
        op: header[1].toLowerCase() as RawSection["op"],
        path: header[2].trim(),
        body: [],
      };
      rawSections.push(current);
      continue;
    }
    if (!current) continue;
    if (current.op === "update" && line.startsWith("*** Move to:")) {
      const dest = line.slice("*** Move to:".length).trim();
      if (dest) current.moveTo = dest;
      continue;
    }
    current.body.push(line);
  }

  const sections: InlineDiffSection[] = [];
  for (const raw of rawSections) {
    if (raw.op === "delete") {
      sections.push({
        path: raw.path,
        op: "delete",
        diff: "",
        numbered: false,
        added: null,
        removed: null,
        totalLines: 0,
        renderedLines: 0,
        capped: false,
      });
      continue;
    }
    if (raw.op === "add") {
      const built = buildPatchAddDiff(raw.body);
      if (!built) continue;
      sections.push({
        path: raw.path,
        op: "create",
        diff: built.diff,
        numbered: true,
        added: built.added,
        removed: 0,
        totalLines: built.totalLines,
        renderedLines: built.renderedLines,
        capped: built.capped,
      });
      continue;
    }
    const built = buildPatchUpdateDiff(raw.body);
    if (!built) {
      // Rename-only update section with no text hunks.
      if (raw.moveTo) {
        sections.push({
          path: raw.path,
          moveTo: raw.moveTo,
          op: "rename",
          diff: "",
          numbered: false,
          added: 0,
          removed: 0,
          totalLines: 0,
          renderedLines: 0,
          capped: false,
        });
      }
      continue;
    }
    sections.push({
      path: raw.path,
      ...(raw.moveTo ? { moveTo: raw.moveTo } : {}),
      op: raw.moveTo ? "rename" : "edit",
      diff: built.diff,
      numbered: built.numbered,
      added: built.added,
      removed: built.removed,
      totalLines: built.totalLines,
      renderedLines: built.renderedLines,
      capped: built.capped,
    });
  }
  return sections;
}

function summarizeSections(
  tool: InlineEditDiff["tool"],
  sections: InlineDiffSection[],
  block: AssistantBlock,
): InlineEditDiff | null {
  if (sections.length === 0) return null;
  const allDelete = sections.every((section) => section.op === "delete");
  let added: number | null = allDelete ? null : 0;
  let removed: number | null = 0;
  let totalLines = 0;
  let capped = false;
  for (const section of sections) {
    totalLines += section.totalLines;
    if (section.capped) capped = true;
    if (section.op !== "delete") {
      if (section.added === null) added = null;
      else if (added !== null) added += section.added;
    }
    if (section.removed === null) removed = null;
    else if (removed !== null) removed += section.removed;
  }
  const statusNote: InlineEditDiff["statusNote"] =
    block.state === "failed" || block.state === "not_run"
      ? "not_applied"
      : block.state === "waiting" || block.state === "queued"
        ? "pending"
        : undefined;
  return {
    tool,
    sections,
    added,
    removed,
    totalLines,
    capped,
    ...(statusNote ? { statusNote } : {}),
  };
}

/**
 * Build an expandable inline diff model for an `edit`, `write`, or `apply_patch`
 * tool block. Returns `null` when the block is another tool or carries no
 * renderable change details.
 */
export function buildInlineEditDiff(block: AssistantBlock): InlineEditDiff | null {
  if (block.type !== "tool") return null;
  const unwrapped = unwrapToolSearch(block.tool || "", parseToolArgs(block.input));
  const tool = unwrapped.name;
  if (tool !== "edit" && tool !== "write" && tool !== "apply_patch") return null;

  const args = unwrapped.args;
  const path = pickPath(args);
  const resultText = typeof block.result === "string" ? block.result : "";

  if (tool === "edit") {
    const symbol = str(args.symbol);
    const hasOld = typeof args.old_string === "string";
    const hasNew = typeof args.new_string === "string";
    if ((hasOld && hasNew) || (symbol && hasNew)) {
      const before = hasOld ? (args.old_string as string) : "";
      const after = args.new_string as string;
      const astMatch = AST_SYMBOL_LINES.exec(resultText);
      const startLine = astMatch ? Number(astMatch[2]) : 1;
      const numbered = Boolean(astMatch);
      const hunkContext = symbol || astMatch?.[1] || undefined;
      const built = buildUnifiedDiffFromStrings(before, after, {
        startLine,
        hunkContext,
      });
      if (built) {
        const repMatch = REPLACEMENTS_RE.exec(resultText);
        const replacements = Math.max(1, Number(repMatch?.[1] ?? 1) || 1);
        const section: InlineDiffSection = {
          path,
          op: "edit",
          diff: built.diff,
          numbered,
          added: built.added * replacements,
          removed: hasOld && before.length === 0 && symbol ? null : built.removed * replacements,
          ...(symbol ? { symbol } : {}),
          ...(replacements > 1 ? { replacements } : {}),
          totalLines: built.totalLines,
          renderedLines: built.renderedLines,
          capped: built.capped,
        };
        return summarizeSections("edit", [section], block);
      }
    }
    const structured = extractStructuredDiff(args) ?? extractStructuredDiff(resultText);
    if (structured) {
      return summarizeSections("edit", parseStandardUnifiedSections(structured, path), block);
    }
    return null;
  }

  if (tool === "write") {
    const structured = extractStructuredDiff(args) ?? extractStructuredDiff(resultText);
    if (structured) {
      return summarizeSections("write", parseStandardUnifiedSections(structured, path), block);
    }
    const content = typeof args.content === "string" ? args.content : undefined;
    if (!content) return null;
    const lines = splitLines(content);
    if (lines.length === 0) return null;
    const allLines = [`@@ -0,0 +1,${lines.length} @@`, ...lines.map((line) => `+${line}`)];
    const { kept, capped } = capDiffLines(allLines, INLINE_DIFF_HARD_LINE_CAP, INLINE_DIFF_MAX_CHARS);
    const section: InlineDiffSection = {
      path,
      op: "write",
      diff: kept.join("\n"),
      numbered: true,
      added: lines.length,
      removed: null,
      totalLines: allLines.length,
      renderedLines: kept.length,
      capped,
    };
    return summarizeSections("write", [section], block);
  }

  // apply_patch
  const patchText = (typeof args.patch === "string" && args.patch)
    || (typeof args.input === "string" && args.input)
    || "";
  if (patchText) {
    const codexSections = parseApplyPatchSections(patchText);
    if (codexSections.length > 0) {
      return summarizeSections("apply_patch", codexSections, block);
    }
    if (looksLikeUnifiedDiff(patchText)) {
      return summarizeSections("apply_patch", parseStandardUnifiedSections(patchText, path), block);
    }
  }
  const structured = extractStructuredDiff(resultText);
  if (structured) {
    return summarizeSections("apply_patch", parseStandardUnifiedSections(structured, path), block);
  }
  return null;
}

/** Combine sections into clean copyable unified-diff text. */
export function formatInlineDiffCopyText(diff: InlineEditDiff): string {
  return diff.sections
    .map((section) => {
      const header = section.op === "delete"
        ? `--- ${section.path}\n+++ /dev/null`
        : section.moveTo
          ? `--- ${section.path}\n+++ ${section.moveTo}`
          : section.path
            ? `--- ${section.path}\n+++ ${section.path}`
            : "";
      return [header, section.diff].filter(Boolean).join("\n");
    })
    .filter(Boolean)
    .join("\n\n");
}
