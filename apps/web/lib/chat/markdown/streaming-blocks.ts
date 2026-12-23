/**
 * Split a streaming reply's markdown into top-level chunks, so a bubble can
 * keep the rendered DOM of every finished chunk and re-render only the last,
 * still-open one per delta.
 *
 * The chunks concatenate back to the source. A boundary is a blank line
 * followed by a line that starts a new top-level block on its own: not
 * indented (list or code continuation), not a further item of a list (one
 * list must stay one list), and not inside a code fence or a display
 * formula. What joins distant parts of a text ends the splitting there: raw
 * HTML and a footnote reach only what follows them, and a link definition
 * also the earlier chunks that use its label, which it joins again. So the
 * chunks drawn one after another are what the whole text draws, and a reply
 * that is finished keeps them as they are.
 */

export const JOINED_SOURCE = /^ {0,3}\[[^\]\n]*\]:|\[\^|^ {0,3}</m;
const FENCE = /^ {0,3}(`{3,}|~{3,})(.*)/;
const LIST_ITEM = /^(?:[-*+]|\d{1,9}[.)])(?:[ \t]|$)/;
const LINK_DEFINITION = /^ {0,3}(\[[^\]\n]+\]):/;
/** A line that starts raw HTML. `<https://…>` is a link. */
const HTML = /^ {0,3}<(?:[/!?]|[a-z][a-z0-9-]*(?:[\s/>]|$))/i;
const CODE_SPAN = /(`+)(?!`)[^\n]*?[^`]\1(?!`)/g;

/** Display formulas (`$$…$$`, `\[…\]`, `\(…\)`) still open after the text
 *  read so far, pairing delimiters in order the way the renderer does. */
interface OpenFormulas { dollars: boolean; bracket: boolean; paren: boolean }

const NO_FORMULAS: OpenFormulas = { dollars: false, bracket: false, paren: false };

function pairOpen(text: string, open: boolean, starts: string, ends: string): boolean {
  for (let from = 0; ;) {
    const at = text.indexOf(open ? ends : starts, from);
    if (at < 0) return open;
    open = !open;
    from = at + 2;
  }
}

function formulasAfter(text: string, before: OpenFormulas): OpenFormulas {
  return {
    dollars: pairOpen(text, before.dollars, "$$", "$$"),
    bracket: pairOpen(text, before.bracket, "\\[", "\\]"),
    paren: pairOpen(text, before.paren, "\\(", "\\)"),
  };
}

const isOpen = (formulas: OpenFormulas) => formulas.dollars || formulas.bracket || formulas.paren;

export function formulaOpen(text: string): boolean {
  return isOpen(formulasAfter(text, NO_FORMULAS));
}

/** What the lines read so far leave open. */
interface Scan {
  /** Where each chunk starts. The last chunk is the open one. */
  starts: number[];
  /** The open code fence, and where its line starts. */
  fence: { char: string; length: number; at: number } | null;
  /** Where the list items of the open chunk start that a list may be cut at:
   *  not indented, outside code and formulas. */
  items: number[];
  afterBlank: boolean;
  /** Whether the last top-level block is, or ends in, a list. */
  inList: boolean;
  /** Formulas the open chunk has not closed. */
  formulas: OpenFormulas;
  /** Something before joins all that follows: no more chunks. */
  joined: boolean;
}

/** Read one line, which starts at `at`. */
function readLine(scan: Scan, src: string, line: string, at: number): void {
  const blank = !line.trim();
  const [, marker, rest = ""] = FENCE.exec(line) ?? [];
  if (scan.fence) {
    if (marker && marker[0] === scan.fence.char && marker.length >= scan.fence.length && !rest.trim()) scan.fence = null;
    scan.afterBlank = blank;
    return;
  }
  const { starts } = scan;
  const head = scan.afterBlank && !blank && !/^\s/.test(line);
  if (head && at > starts[starts.length - 1] && !scan.joined
    && !(scan.inList && LIST_ITEM.test(line)) && !isOpen(scan.formulas)) {
    starts.push(at);
    scan.items = [];
    scan.formulas = NO_FORMULAS;
  }
  if (LIST_ITEM.test(line) && !isOpen(scan.formulas)) scan.items.push(at);
  // An item right under a heading or a sentence starts a list too.
  if (head || LIST_ITEM.test(line)) scan.inList = LIST_ITEM.test(line);
  scan.afterBlank = blank;
  // "```x```" on one line is a code span.
  if (marker && !(marker[0] === "`" && rest.includes("`"))) {
    scan.fence = { char: marker[0], length: marker.length, at };
    return;
  }
  if (line.includes("$$") || line.includes("\\")) scan.formulas = formulasAfter(line.replace(CODE_SPAN, ""), scan.formulas);
  const label = LINK_DEFINITION.exec(line)?.[1];
  if (label) {
    const used = starts.findIndex((start, chunk) =>
      src.slice(start, starts[chunk + 1] ?? at).toLowerCase().includes(label.toLowerCase()));
    if (used >= 0) starts.length = used + 1;
  }
  scan.joined ||= !!label || HTML.test(line) || line.includes("[^");
}

export type OpenChunk = Readonly<Pick<Scan, "fence" | "items" | "joined">>;

const newScan = (): Scan => ({ starts: [0], fence: null, items: [], afterBlank: true, inList: false, formulas: NO_FORMULAS, joined: false });

/** The chunks of one text while it grows. Whole lines are read once; only
 *  the last, unfinished one is read again as it grows, so a delta costs the
 *  same at any length. A text that did not just grow is read from the start. */
export class MarkdownChunks {
  private src = "";
  /** Where the first line not read for good starts. */
  private read = 0;
  private scan = newScan();

  /** Where each chunk of `src` starts, and whether the chunks before the
   *  open one may have changed (`src` does not extend the text before).
   *  `open` is what the open chunk's writer needs (open-block-writer.ts). */
  of(src: string): { starts: readonly number[]; grew: boolean; open: OpenChunk } {
    const grew = src.startsWith(this.src);
    if (!grew) {
      this.read = 0;
      this.scan = newScan();
    }
    this.src = src;
    for (let end = src.indexOf("\n", this.read); end >= 0; end = src.indexOf("\n", this.read)) {
      readLine(this.scan, src, src.slice(this.read, end + 1), this.read);
      this.read = end + 1;
    }
    if (this.read === src.length) return { starts: this.scan.starts, grew, open: this.scan };
    const last = { ...this.scan, starts: [...this.scan.starts], items: [] };
    readLine(last, src, src.slice(this.read), this.read);
    return { starts: last.starts, grew, open: { fence: last.fence, items: this.scan.items, joined: last.joined } };
  }
}
