/** What the Review pane shows of a file's diff, as plain data so tests
 *  can load it without the React renderer. */
import { parseUnifiedDiff, type DiffLine } from "../../chat/messages/turn-files/unified-diff-parse.ts";
import { fileCapabilities, fileExtension } from "../../../lib/documents/file-formats.ts";

export type { DiffLine };

const HUNK = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@ ?(.*)$/;
const FILE_HEADER = /^(---|\+\+\+|diff |index |new file mode|deleted file mode|old mode|new mode|similarity index|rename from|rename to|Binary files)/;

/** "Lines 1–232" for a hunk, counted on the side that has lines. */
export function hunkRange(header: string): { from: number; to: number; context: string } | null {
  const match = HUNK.exec(header);
  if (!match) return null;
  const oldStart = Number(match[1]);
  const oldLength = match[2] === undefined ? 1 : Number(match[2]);
  const newStart = Number(match[3]);
  const newLength = match[4] === undefined ? 1 : Number(match[4]);
  const [start, length] = newLength > 0 ? [newStart, newLength] : [oldStart, oldLength];
  return { from: start, to: start + Math.max(length, 1) - 1, context: match[5].trim() };
}

/** Rows worth showing: the pane's file header already names the file. */
export function reviewRows(diff: string): DiffLine[] {
  return parseUnifiedDiff(diff).filter((row) => row.kind !== "meta" || !FILE_HEADER.test(row.text));
}

/** Files that read better rendered than as a diff: documents and images. */
export function canPreview(file: { path: string; op?: string }): boolean {
  if (file.op === "delete") return false;
  if (["md", "markdown", "mdx"].includes(fileExtension(file.path))) return true;
  const kind = fileCapabilities(file.path).preview;
  return kind === "image" || kind === "pdf";
}

/** One hunk as the server's `review_revert_hunk` and `review_stage` take
 *  it: the old side (context and removed lines), the new side (context and
 *  added lines) and the body as shown, each line with its sign. */
export interface ReviewHunk {
  old_start: number;
  new_start: number;
  old_lines: string[];
  new_lines: string[];
  lines: string[];
  /** Whole on this page, in the working file's segment, plain text. */
  revertible: boolean;
  /** Whole on this page and plain text: Stage / Unstage can take it. A
   *  new or deleted file is staged as a whole file instead. */
  stageable: boolean;
  /** Set when the hunk changes whether the file ends with a newline. */
  final_newline?: "added" | "removed";
}

/** The hunks of a diff page, in the order its hunk rows appear. A hunk
 *  cut by the page edge is shown but can be neither reverted nor staged: at
 *  the end its counted lines are missing, at the start the server says that
 *  the page is `continued`. A staged (base-to-index) hunk cannot be
 *  reverted. */
export function reviewHunks(diff: string, op?: string, continued = false): ReviewHunk[] {
  type Draft = ReviewHunk & {
    oldCount: number; newCount: number; inIndex: boolean; plain: boolean;
    /** The sides whose last line has no newline. */
    oldOpen: boolean; newOpen: boolean;
  };
  const hunks: Draft[] = [];
  let staged = false;
  let current: Draft | null = null;
  for (const row of parseUnifiedDiff(diff)) {
    if (row.kind === "meta") {
      if (row.text.startsWith("+++")) staged = row.text.includes("[base-to-index]");
      else if (row.text.startsWith("\\") && current) {
        const sign = current.lines.at(-1)?.[0];
        if (sign !== "+") current.oldOpen = true;
        if (sign !== "-") current.newOpen = true;
      }
      continue;
    }
    if (row.kind === "hunk") {
      const match = HUNK.exec(row.text);
      current = {
        old_start: match ? Number(match[1]) : 0,
        new_start: match ? Number(match[3]) : 0,
        old_lines: [],
        new_lines: [],
        lines: [],
        revertible: false,
        stageable: false,
        inIndex: staged,
        plain: !!match && op !== "add" && op !== "delete" && !(continued && hunks.length === 0),
        oldOpen: false,
        newOpen: false,
        oldCount: match ? (match[2] === undefined ? 1 : Number(match[2])) : -1,
        newCount: match ? (match[4] === undefined ? 1 : Number(match[4])) : -1,
      };
      hunks.push(current);
      continue;
    }
    if (!current) continue;
    const text = row.text.slice(1);
    current.lines.push(row.text);
    if (row.kind !== "add") current.old_lines.push(text);
    if (row.kind !== "del") current.new_lines.push(text);
  }
  return hunks.map(({ oldCount, newCount, inIndex, plain, oldOpen, newOpen, ...hunk }) => {
    const whole = plain && hunk.old_lines.length === oldCount && hunk.new_lines.length === newCount;
    return {
      ...hunk, revertible: whole && !inIndex, stageable: whole,
      ...(oldOpen === newOpen ? {} : { final_newline: oldOpen ? "added" as const : "removed" as const }),
    };
  });
}

/** The line of the working file where a hunk's first change is, for a code
 *  editor: a removed line counts as the one that follows it. */
export function hunkFirstChange(hunk: Pick<ReviewHunk, "new_start" | "lines">): number {
  const before = hunk.lines.findIndex((line) => !line.startsWith(" "));
  return Math.max(1, hunk.new_start + Math.max(0, before));
}

/** Where a diff row sits in its file: a removed line by its old number,
 *  any other by its new one. */
export function rowLine(row: Pick<DiffLine, "kind" | "oldNo" | "newNo">): { side: "old" | "new"; line: number } {
  return row.kind === "del"
    ? { side: "old", line: Number(row.oldNo) }
    : { side: "new", line: Number(row.newNo) };
}

/** The line of the working file a diff row stands at: a removed line counts
 *  as the one that follows it, as in hunkFirstChange. */
export function workingLine(rows: readonly Pick<DiffLine, "kind" | "newNo">[], index: number): number {
  for (let at = index; at < rows.length && rows[at].kind !== "hunk"; at += 1) {
    if (rows[at].kind === "add" || rows[at].kind === "ctx") return Number(rows[at].newNo);
  }
  for (let at = index - 1; at >= 0 && rows[at].kind !== "hunk"; at -= 1) {
    if (rows[at].kind === "add" || rows[at].kind === "ctx") return Number(rows[at].newNo) + 1;
  }
  return 1;
}

function commentBlock(rel: string, side: "old" | "new", line: number | string, quote: string, comment: string): string {
  const where = side === "old" ? `\`${rel}\` line ${line} (removed)` : `\`${rel}\` line ${line}`;
  const quoted = (quote || " ").split("\n").map((text) => `> ${text}`).join("\n");
  return `${where}:\n${quoted}\n${comment.trim()}`;
}

/** A line comment as it goes into a message: file and line, the quoted
 *  line, then the comment. */
export function lineCommentText(rel: string, row: Pick<DiffLine, "kind" | "text" | "oldNo" | "newNo">, comment: string): string {
  const { side } = rowLine(row);
  return commentBlock(rel, side, side === "old" ? row.oldNo : row.newNo, row.text.slice(1), comment);
}

/** The one message that sends every pending line comment to the agent. */
export function reviewCommentsMessage(comments: readonly {
  rel: string; side: "old" | "new"; line: number; quote: string; body: string;
}[]): string {
  const blocks = comments.map((comment) => commentBlock(comment.rel, comment.side, comment.line, comment.quote, comment.body));
  return ["Please address my review comments on these changes:", ...blocks].join("\n\n");
}

/** The message a finding's Fix sends. */
export function findingFixText(finding: { rel: string; line: number; severity: string; body: string }): string {
  return `Please fix this review finding (${finding.severity}) in \`${finding.rel}\` line ${finding.line}:\n\n${finding.body.trim()}`;
}

export type ReviewDiffLayout = "unified" | "split";

export interface SplitDiffCell {
  row: DiffLine;
  /** Original index in `reviewRows(diff)`, used directly by word-diff and syntax maps. */
  index: number;
}

export type ReviewSplitRow =
  | { kind: "hunk"; row: DiffLine; index: number; hunkIndex: number }
  | { kind: "meta"; row: DiffLine; index: number }
  | { kind: "pair"; left: SplitDiffCell | null; right: SplitDiffCell | null };

/** Pair unified diff rows for side-by-side Split rendering while preserving each
 *  cell's original row index so Wave 2A word-diff and syntax-highlight maps apply
 *  directly with zero recomputation. Interleaved EOF no-newline notes stay attached
 *  right after their change block without breaking del/add pairing. */
export function reviewSplitRows(rows: readonly DiffLine[]): ReviewSplitRow[] {
  const out: ReviewSplitRow[] = [];
  let hunkIndex = -1;
  let i = 0;

  while (i < rows.length) {
    const row = rows[i];
    if (row.kind === "hunk") {
      hunkIndex += 1;
      out.push({ kind: "hunk", row, index: i, hunkIndex });
      i += 1;
      continue;
    }
    if (row.kind === "meta") {
      out.push({ kind: "meta", row, index: i });
      i += 1;
      continue;
    }
    if (row.kind === "ctx") {
      const cell: SplitDiffCell = { row, index: i };
      out.push({ kind: "pair", left: cell, right: cell });
      i += 1;
      continue;
    }

    // Collect a contiguous change block (dels followed by adds, tolerating
    // interleaved `\ No newline at end of file` meta lines).
    const dels: SplitDiffCell[] = [];
    const adds: SplitDiffCell[] = [];
    const metas: Array<{ row: DiffLine; index: number }> = [];

    while (i < rows.length && (rows[i].kind === "del" || rows[i].kind === "meta")) {
      if (rows[i].kind === "del") dels.push({ row: rows[i], index: i });
      else metas.push({ row: rows[i], index: i });
      i += 1;
    }
    while (i < rows.length && (rows[i].kind === "add" || rows[i].kind === "meta")) {
      if (rows[i].kind === "add") adds.push({ row: rows[i], index: i });
      else metas.push({ row: rows[i], index: i });
      i += 1;
    }

    const pairs = Math.max(dels.length, adds.length);
    for (let k = 0; k < pairs; k += 1) {
      out.push({
        kind: "pair",
        left: dels[k] ?? null,
        right: adds[k] ?? null,
      });
    }
    for (const meta of metas) {
      out.push({ kind: "meta", row: meta.row, index: meta.index });
    }
  }

  return out;
}

export type ReviewShortcutAction = "prev-file" | "next-file" | "next-hunk" | "prev-hunk";

const BLOCKED_SHORTCUT_SELECTOR = [
  "input",
  "textarea",
  "select",
  "[contenteditable]",
  "[contenteditable='true']",
  "[contenteditable='']",
  "[role='dialog']",
  "[role='alertdialog']",
  "dialog",
  "[role='menu']",
  "[role='listbox']",
].join(",");

function elementBlockedForReviewShortcut(node: unknown): boolean {
  if (!node || typeof node !== "object") return false;
  const el = node as {
    nodeType?: number;
    tagName?: string;
    isContentEditable?: boolean;
    getAttribute?: (name: string) => string | null;
    closest?: (selector: string) => Element | null;
    parentElement?: Element | null;
  };
  const target = el.nodeType === 1 ? el : el.parentElement;
  if (!target) return false;
  const tag = (target.tagName ?? "").toUpperCase();
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || tag === "DIALOG") return true;
  if ((target as { isContentEditable?: boolean }).isContentEditable) return true;
  const contentEditable = target.getAttribute?.("contenteditable");
  if (contentEditable !== null && contentEditable !== undefined && contentEditable !== "false") return true;
  if (typeof target.closest === "function" && target.closest(BLOCKED_SHORTCUT_SELECTOR)) return true;
  return false;
}

/** Whether `el` and every ancestor up to the document root are rendered/visible
 *  (catching `app-shell.tsx`'s inline `display: none` on inactive center tabs,
 *  `.hidden`, `hidden`, `aria-hidden="true"`, `inert`, and computed styles). */
export function isElementVisible(el: Element | null | undefined): boolean {
  if (!el) return false;
  let node: Element | null = el;
  while (node) {
    if ("isConnected" in node && node.isConnected === false) return false;
    const html = node as HTMLElement;
    if (html.hidden || node.hasAttribute?.("hidden")) return false;
    if (node.getAttribute?.("aria-hidden") === "true") return false;
    if (node.hasAttribute?.("inert")) return false;
    if (node.classList?.contains("hidden")) return false;
    const inlineDisplay = html.style?.display;
    const inlineVisibility = html.style?.visibility;
    if (inlineDisplay === "none" || inlineVisibility === "hidden") return false;
    if (typeof window !== "undefined" && typeof window.getComputedStyle === "function") {
      try {
        const computed = window.getComputedStyle(node);
        if (computed?.display === "none" || computed?.visibility === "hidden") return false;
      } catch {
        /* ignore synthetic DOM nodes without view */
      }
    }
    node = node.parentElement;
  }
  return true;
}

const MODAL_DIALOG_SELECTOR = '[role="dialog"], [role="alertdialog"], dialog[open]';

/** Whether any visible modal dialog is currently open in `doc`. */
export function hasOpenModalDialog(doc?: Document | null): boolean {
  const rootDoc = doc ?? (typeof document !== "undefined" ? document : null);
  if (!rootDoc || typeof rootDoc.querySelectorAll !== "function") return false;
  for (const el of rootDoc.querySelectorAll(MODAL_DIALOG_SELECTOR)) {
    if (isElementVisible(el)) return true;
  }
  return false;
}

/** Strictly ignore Review pane shortcuts whenever focus or the event target is
 *  inside an editable control, dialog, or open menu/listbox, or when any
 *  visible modal dialog is open on the page. */
export function isReviewShortcutBlocked(
  target: EventTarget | null | undefined,
  activeElement?: Element | null,
  doc?: Document | null,
): boolean {
  return elementBlockedForReviewShortcut(target)
    || elementBlockedForReviewShortcut(activeElement)
    || hasOpenModalDialog(doc);
}

/** Resolve `[`/`]` (prev/next file) and `j`/`k` (next/prev hunk) shortcuts. */
export function resolveReviewShortcut(
  event: {
    key: string;
    ctrlKey?: boolean;
    metaKey?: boolean;
    altKey?: boolean;
    defaultPrevented?: boolean;
    isComposing?: boolean;
    keyCode?: number;
    target?: EventTarget | null;
  },
  activeElement?: Element | null,
  doc?: Document | null,
): ReviewShortcutAction | null {
  if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey) return null;
  if (event.isComposing || event.keyCode === 229) return null;
  if (isReviewShortcutBlocked(event.target, activeElement, doc)) return null;
  switch (event.key) {
    case "[": return "prev-file";
    case "]": return "next-file";
    case "j": return "next-hunk";
    case "k": return "prev-hunk";
    default: return null;
  }
}

/** Clamp file stepping across `[0, count - 1]`. Returns -1 when empty. */
export function stepFileIndex(current: number, count: number, direction: "prev" | "next"): number {
  if (count <= 0) return -1;
  if (current < 0) return direction === "next" ? 0 : count - 1;
  return direction === "next"
    ? Math.min(current + 1, count - 1)
    : Math.max(current - 1, 0);
}

/** Clamp hunk stepping across `[0, count - 1]`. Returns -1 when no hunks exist. */
export function stepHunkIndex(current: number, count: number, direction: "prev" | "next"): number {
  if (count <= 0) return -1;
  if (current < 0) return direction === "next" ? 0 : count - 1;
  return direction === "next"
    ? Math.min(current + 1, count - 1)
    : Math.max(current - 1, 0);
}
