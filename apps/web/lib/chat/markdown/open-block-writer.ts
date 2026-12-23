/**
 * Goes on with the open code block or list of a streaming reply in place.
 *
 * The open chunk (streaming-blocks.ts) is drawn by the normal path; once it
 * is long, a writer takes it over. It keeps what is far enough behind the end
 * and draws only the end again, so a piece costs the same at any length. What
 * is kept is cut off only where the end drawn alone comes out as it did with
 * all of the block before it. Whenever a writer cannot go on, it says so and
 * the normal path draws the chunk again, as it does once the block is closed.
 */
import { HIGHLIGHT_MAX, highlightCode, highlightLanguage } from "./code-highlight.ts";
import type { OpenChunk } from "./streaming-blocks.ts";

export interface OpenBlockWriter {
  /** Draw `text`, which the text drawn before starts. False: draw it whole. */
  write(text: string, open: OpenChunk): boolean;
}

/** A shorter block is simply drawn again. */
const LONG = 1500;

function removeAfter(parent: Element, last: ChildNode | null): void {
  while (parent.lastChild !== last) parent.lastChild!.remove();
}

/* ---- Code ---------------------------------------------------------- */

/** Lines kept open behind the end of code, so that what is written next
 *  can still change how they look. */
const OPEN_LINES = 20;
const TOKEN = /<span[^>]*>|<\/span>|&[#\w]+;|[^<&]+/g;

const escapeCode = (code: string) => code.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");

/** A script or style sheet in HTML. The highlighter guesses its language
 *  from all of it, so no part of an open one is drawn alone. */
const GUESSED = /^<span class="language-/;
const GUESSES = /^(?:x?html|svg|xml)$/;

interface OpenSpan { tag: string; at: number }

/** Highlighted HTML cut after `length` characters of its text: both sides
 *  balanced, and the spans open at the cut with where they start in the text. */
function cutHtml(html: string, length: number): { before: string; after: string; opened: OpenSpan[] } {
  const open: OpenSpan[] = [];
  let passed = 0, cut = 0;
  for (const { 0: token, index } of html.matchAll(TOKEN)) {
    cut = index;
    if (token === "</span>") open.pop();
    else if (passed === length) break;
    else if (token[0] === "<") open.push({ tag: token, at: passed });
    else {
      const size = token[0] === "&" ? 1 : token.length;
      if (passed + size > length) {
        cut += length - passed;
        passed = length;
        break;
      }
      passed += size;
    }
    cut += token.length;
  }
  const side = (part: string) => part.replace(/<span[^>]*><\/span>/g, "");
  return {
    before: side(html.slice(0, cut) + "</span>".repeat(open.length)),
    after: side(open.map(({ tag }) => tag).join("") + html.slice(cut)),
    opened: open,
  };
}

/** Where the last `count` lines of `code` start, or 0. */
function lastLines(code: string, count: number): number {
  let at = code.length;
  for (let n = 0; n < count && at > 0; n += 1) at = code.lastIndexOf("\n", at - 1);
  return Math.max(0, at + 1);
}

/** A button of the card that comes with the code: SVG and HTML have one. */
const PREVIEWED: Record<string, RegExp> = { svg: /<svg\b/i, html: /<[a-z!]/i, htm: /<[a-z!]/i };

const languageOf = (card: Element) => card.querySelector(".md-code-lang")!.textContent!.toLowerCase();

class CodeWriter implements OpenBlockWriter {
  private readonly buttons: Element;
  private readonly code: Element;
  private readonly fenceAt: number;
  /** Indent of the fence, which its lines have as well (code of a list item). */
  private readonly indent: string;
  private language: string | null;
  /** Where the part drawn again starts in the text. */
  private from: number;
  /** The lines that open what the code is inside of there: a comment, a string. */
  private context = "";
  /** The last node of `code` before that part, and the code up to there: the
   *  text, for when it must lose its colours, and its length escaped. */
  private kept: ChildNode | null = null;
  private keptSize = 0;
  private keptText = "";
  /** The next length of the open part at which to cut it. */
  private cutAt = 0;

  constructor(code: Element, text: string, open: OpenChunk) {
    const { at } = open.fence!;
    this.code = code;
    const card = code.closest(".md-code")!;
    this.buttons = card.querySelector(".md-code-actions")!;
    this.fenceAt = at;
    this.indent = /^ */.exec(text.slice(at, at + 4))![0];
    this.language = highlightLanguage(languageOf(card));
    this.from = text.indexOf("\n", at) + 1;
  }

  /** The code written from `from` on as the block shows it, or null when
   *  only the normal path knows. */
  open(text: string): string | null {
    let code = text.slice(this.from);
    // The first characters of an indent say nothing yet.
    if (this.indent) code = code.replace(/\n +$/, (end) => (end.length <= this.indent.length ? "\n" : end));
    if (/[\r\u00a0]/.test(code) || (this.indent && code.includes("\t"))) return null;
    if (this.indent) {
      const lines = code.split("\n");
      if (lines.some((line) => line && !line.startsWith(this.indent))) return null;
      code = lines.map((line) => line.slice(this.indent.length)).join("\n");
    }
    // The fence takes one line end before it, and the block ends with one. A
    // list item drops all the space at its end.
    return `${this.code.closest("li") ? code.trimEnd() : code.replace(/\n{1,2}$/, "")}\n`;
  }

  write(text: string, { fence, joined }: OpenChunk): boolean {
    if (fence?.at !== this.fenceAt || joined) return false;
    // The normal path also puts back what the reader pressed in the card.
    if (this.buttons.querySelector('[aria-pressed="true"]')) return false;
    const code = this.open(text);
    if (code === null) return false;
    if (this.language && this.keptSize + escapeCode(code).length > HIGHLIGHT_MAX) {
      this.language = null;
      this.context = "";
      this.code.textContent = this.keptText;
      this.kept = this.code.lastChild;
      this.keptText = "";
    }
    const { html, modes } = this.draw(this.context + code);
    this.put(cutHtml(html, this.context.length).after);
    if (code.length > this.cutAt) this.cut(text, code, html, modes);
    return true;
  }

  private draw(code: string): { html: string; modes: readonly unknown[] } {
    return this.language ? highlightCode(code, this.language) : { html: escapeCode(code), modes: [] };
  }

  /** Put `html` after the kept nodes. */
  private put(html: string): void {
    removeAfter(this.code, this.kept);
    const box = document.createElement("div");
    box.innerHTML = html;
    this.code.append(...box.childNodes);
  }

  /** Keep the lines before the last ones, if those can be drawn alone. */
  private cut(text: string, code: string, html: string, modes: readonly unknown[]): void {
    this.cutAt = Math.max(LONG, code.length * 1.5);
    const all = this.context + code, before = this.context.length;
    for (const lines of [OPEN_LINES, OPEN_LINES + 7, OPEN_LINES + 15]) {
      const at = lastLines(code, lines + 1);
      if (!at) return;
      const { before: left, after, opened } = cutHtml(html, before + at);
      if (GUESSES.test(this.language ?? "") && opened.some(({ tag }) => GUESSED.test(tag))) return;
      const context = [...new Set(opened.map(({ at: from }) => (from ? all.lastIndexOf("\n", from - 1) + 1 : 0)))]
        .map((from) => all.slice(from, all.indexOf("\n", from) + 1)).join("");
      const alone = this.draw(context + code.slice(at));
      if (cutHtml(alone.html, context.length).after !== after
        || alone.modes.length !== modes.length || alone.modes.some((mode, n) => mode !== modes[n])) continue;
      this.put(cutHtml(left, before).after);
      this.kept = this.code.lastChild;
      this.put(after);
      if (this.language) this.keptText += code.slice(0, at);
      this.keptSize += escapeCode(code.slice(0, at)).length;
      for (let n = code.slice(0, at).split("\n").length; n > 1; n -= 1) this.from = text.indexOf("\n", this.from) + 1;
      this.context = context;
      this.cutAt = Math.max(LONG, (code.length - at) * 1.5);
      return;
    }
  }
}

/* ---- Lists --------------------------------------------------------- */

class ListWriter implements OpenBlockWriter {
  private readonly list: Element;
  private readonly draw: (src: string) => Element;
  /** Every item holds paragraphs, as in a list with blank lines. */
  private readonly loose: boolean;
  /** An item before the end that makes it the list it is part of. */
  private readonly context: string;
  /** Where the part drawn again starts in the text, and the last item before it. */
  private from: number;
  private kept: ChildNode | null = null;
  private cutAt = 0;

  constructor(list: Element, first: number, text: string, draw: (src: string) => Element) {
    this.list = list;
    this.draw = draw;
    this.loose = list.firstElementChild?.firstElementChild?.tagName === "P";
    this.context = `${/^\S+/.exec(text.slice(first, first + 12))![0]} x\n${this.loose ? "\n" : ""}`;
    this.from = first;
  }

  /** The items `src` draws, each with the line end before it, or null when
   *  they are not the end of this list. */
  private items(src: string): ChildNode[] | null {
    const box = this.draw(this.context + src);
    const list = box.firstElementChild, head = list?.firstElementChild;
    if (box.childElementCount !== 1 || list!.tagName !== this.list.tagName || !head) return null;
    if ((head.firstElementChild?.tagName === "P") !== this.loose) return null;
    while (list!.firstChild !== head) list!.firstChild!.remove();
    head.remove();
    return [...list!.childNodes];
  }

  write(text: string, { fence, items, joined }: OpenChunk): boolean {
    // Long code in an item has its own writer.
    if (joined || (fence && text.length - fence.at > LONG)) return false;
    const drawn = this.items(text.slice(this.from));
    if (!drawn) return false;
    removeAfter(this.list, this.kept);
    this.list.append(...drawn);
    if (text.length - this.from > this.cutAt) this.cut(text, items);
    return true;
  }

  /** Whether the list as the normal path drew it ends as `write` ends it. */
  matches(text: string): boolean {
    const drawn = this.items(text.slice(this.from));
    return !!drawn && html(drawn) === html([...this.list.childNodes]);
  }

  /** Keep the items before the last ones, if those can be drawn alone. */
  private cut(text: string, items: readonly number[]): void {
    this.cutAt = Math.max(LONG, (text.length - this.from) * 1.5);
    const at = items.at(-3);
    if (at === undefined || at <= this.from) return;
    const alone = this.items(text.slice(at));
    if (!alone || html([...this.list.childNodes].slice(-alone.length)) !== html(alone)) return;
    this.kept = this.list.childNodes[this.list.childNodes.length - alone.length - 1];
    this.from = at;
    this.cutAt = Math.max(LONG, (text.length - at) * 1.5);
  }
}

const html = (nodes: ChildNode[]) => nodes.map((node) => (node as Element).outerHTML ?? node.textContent).join("");

/* ---- Which --------------------------------------------------------- */

/** A writer for the chunk from `start` on, which the normal path has just
 *  drawn as `nodes`, or null: it is short, or not a block written this way.
 *  `draw` is the normal path for a piece of markdown. */
export function openBlockWriter(
  nodes: readonly ChildNode[], text: string, start: number, chunk: OpenChunk, draw: (src: string) => Element,
): OpenBlockWriter | null {
  if (chunk.joined || text.length - start < LONG) return null;
  const last = nodes.findLast((node) => node.nodeType === 1) as Element | undefined;
  if (!last) return null;
  if (chunk.fence) {
    if (text.length - chunk.fence.at < LONG) return null;
    const code = [...(last.matches(".md-code") ? [last] : last.querySelectorAll(".md-code"))].at(-1)?.querySelector("pre > code");
    // Mermaid draws in its card, and takes the source from it.
    if (!code || code.matches(".language-mermaid")) return null;
    const lang = languageOf(code.closest(".md-code")!);
    const written = text.slice(chunk.fence.at, text.lastIndexOf("\n"));
    if (PREVIEWED[lang] && !PREVIEWED[lang].test(written.slice(written.indexOf("\n") + 1))) return null;
    const writer = new CodeWriter(code, text, chunk);
    return writer.open(text) === code.textContent ? writer : null;
  }
  if (last.tagName !== "UL" && last.tagName !== "OL") return null;
  // An item whose first line is still being written is not among the items.
  for (const count of [last.childElementCount, last.childElementCount - 1]) {
    const first = chunk.items.at(-count);
    if (!count || first === undefined) continue;
    const writer = new ListWriter(last, first, text, draw);
    if (writer.matches(text)) return writer;
  }
  return null;
}
