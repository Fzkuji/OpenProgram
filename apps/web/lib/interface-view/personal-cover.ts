/**
 * Covers personal information in the text a page draws, while it is hidden.
 *
 * The CSS Custom Highlight API paints over the found characters; the document
 * itself stays as it is, so copying, drafts, search and React's own updates
 * see the whole text. An observer looks only at the text that was added or
 * changed, in the same task and therefore before it is painted. Names come
 * from the Worker (`GET /api/personal-info`) and are kept in localStorage
 * while hiding is on, so a restart covers them from the first text on and the
 * App's small windows know them too.
 *
 * Coloured code, a terminal and the file tree draw one line as several texts.
 * There a name is also looked for across the pieces.
 *
 * What is drawn without text is covered by its component: a picture or a
 * whole box through `data-personal` (styles/base/personal.css), the person's
 * own name and avatar through `useUserProfile`.
 */
import { DEFAULT_USER_PROFILE, getUserProfile, subscribeUserProfile } from "@/lib/prefs/user-profile";
import { interfaceView, subscribeInterfaceView } from "./store";
import { personalMatcher, type PersonalMatcher } from "./personal-text.ts";

export const NAMES_KEY = "openprogram.personal-names";
const HIGHLIGHT = "personal";
/** Above the find bar's and the code rain's highlights. */
const PRIORITY = 100;
const NOT_DRAWN = new Set(["SCRIPT", "STYLE", "TEMPLATE", "NOSCRIPT"]);
const FIELDS = "input, textarea";
/** Boxes whose lines are drawn in pieces: highlighted code, the editor, a terminal row. */
const PIECES = "pre, .cm-line, .xterm-rows > div";
/** How far a name is followed into the pieces beside a text. */
const REACH = 160;
/** The file tree draws its rows in a shadow root, and a long name as two halves, each written twice. */
const TREE = "file-tree-container";
const HALVES = '[data-truncate-group-container="middle"]';
const WATCHED: MutationObserverInit = { childList: true, characterData: true, subtree: true, attributeFilter: ["value"] };
const FIELD_EVENTS = ["input", "focusin", "focusout"] as const;
type Field = HTMLInputElement | HTMLTextAreaElement;
const isField = (node: unknown): node is Field =>
  node instanceof HTMLInputElement || node instanceof HTMLTextAreaElement;

/** Whether this browser can cover characters inside a text. */
export function coversText(): boolean {
  return typeof CSS !== "undefined" && "highlights" in CSS && typeof Highlight === "function" && typeof StaticRange === "function";
}

function storedNames(): string[] {
  try {
    const saved = JSON.parse(localStorage.getItem(NAMES_KEY) || "[]") as unknown;
    return Array.isArray(saved) ? saved.filter((name): name is string => typeof name === "string") : [];
  } catch {
    return [];
  }
}

/** The kept names and the one the person gave themselves in Settings. */
function wantedNames(): string[] {
  const own = getUserProfile().name.trim();
  return own && own !== DEFAULT_USER_PROFILE.name ? [own, ...storedNames()] : storedNames();
}

/** A text that leaves the page, such as a notification: what the page would
 *  cover is replaced while personal information is hidden. */
export function withoutPersonal(text: string): string {
  if (!interfaceView().hidePersonal) return text;
  let shown = "";
  let from = 0;
  for (const [start, end] of personalMatcher(wantedNames())(text)) {
    shown += `${text.slice(from, start)}•••`;
    from = end;
  }
  return shown + text.slice(from);
}

class Cover {
  private readonly highlight = new Highlight();
  private readonly covered = new Map<Text, StaticRange[]>();
  private readonly observer = new MutationObserver((records) => this.follow(records));
  private match: PersonalMatcher;
  private readonly onInput = (event: Event) => {
    if (isField(event.target)) this.field(event.target);
  };

  constructor(names: readonly string[]) {
    this.match = personalMatcher(names);
    this.highlight.priority = PRIORITY;
    CSS.highlights.set(HIGHLIGHT, this.highlight);
    // React writes a changed value of an input into its attribute too.
    this.observer.observe(document.body, WATCHED);
    for (const name of FIELD_EVENTS) document.addEventListener(name, this.onInput, true);
    this.add(document.body);
  }

  names(names: readonly string[]): void {
    this.match = personalMatcher(names);
    this.add(document.body);
  }

  stop(): void {
    this.observer.disconnect();
    for (const name of FIELD_EVENTS) document.removeEventListener(name, this.onInput, true);
    CSS.highlights.delete(HIGHLIGHT);
    this.covered.clear();
    for (const mark of ["data-personal-value", "data-personal-label"]) {
      for (const element of document.querySelectorAll(`[${mark}]`)) element.removeAttribute(mark);
    }
  }

  private follow(records: MutationRecord[]): void {
    for (const record of records) {
      if (record.type === "characterData") {
        this.text(record.target as Text);
        continue;
      }
      if (record.type === "attributes") {
        if (isField(record.target)) this.field(record.target);
        continue;
      }
      for (const node of record.removedNodes) if (!node.isConnected) this.each(node, (text) => this.uncover(text));
      for (const node of record.addedNodes) if (node.isConnected) this.add(node);
    }
  }

  private each(node: Node, visit: (text: Text) => void): void {
    if (node.nodeType === Node.TEXT_NODE) {
      visit(node as Text);
      return;
    }
    if (node.nodeType !== Node.ELEMENT_NODE) return;
    this.inside(node, visit);
    for (const tree of this.trees(node as Element)) if (tree.shadowRoot) this.inside(tree.shadowRoot, visit);
  }

  private inside(root: Node, visit: (text: Text) => void): void {
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    for (let text = walker.nextNode(); text; text = walker.nextNode()) visit(text as Text);
  }

  private trees(element: Element): Element[] {
    return element.matches(TREE) ? [element] : [...element.querySelectorAll(TREE)];
  }

  private add(node: Node): void {
    this.each(node, (text) => this.text(text));
    if (!(node instanceof Element)) return;
    for (const { shadowRoot } of this.trees(node)) if (shadowRoot) this.observer.observe(shadowRoot, WATCHED);
    if (isField(node)) this.field(node);
    else for (const field of node.querySelectorAll<Field>(FIELDS)) this.field(field);
  }

  private uncover(text: Text): void {
    const ranges = this.covered.get(text);
    if (!ranges) return;
    for (const range of ranges) this.highlight.delete(range);
    this.covered.delete(text);
  }

  private text(text: Text): void {
    this.uncover(text);
    const parent = text.parentElement;
    if (NOT_DRAWN.has(parent?.tagName ?? "")) return;
    if (parent instanceof SVGElement) {
      // A highlight does not change the colour of characters in a drawing: the label is not drawn.
      parent.toggleAttribute("data-personal-label", this.match(text.data).length > 0);
      return;
    }
    const box = parent?.closest(PIECES);
    const ranges = box ? this.acrossPieces(text, box)
      : this.halved(text, parent) ? [new StaticRange({ startContainer: text, startOffset: 0, endContainer: text, endOffset: text.length })]
        : this.match(text.data).map(([startOffset, endOffset]) =>
          new StaticRange({ startContainer: text, startOffset, endContainer: text, endOffset }));
    if (!ranges.length) return;
    for (const range of ranges) this.highlight.add(range);
    this.covered.set(text, ranges);
  }

  /** What is found in `text` together with the pieces beside it on the same line. */
  private acrossPieces(text: Text, box: Element): StaticRange[] {
    const pieces = [...this.beside(text, box, false).reverse(), text, ...this.beside(text, box, true)];
    const starts: number[] = [];
    let line = "";
    for (const piece of pieces) {
      starts.push(line.length);
      line += piece.data;
    }
    const from = starts[pieces.indexOf(text)]!;
    const until = from + text.length;
    return this.match(line).filter(([start, end]) => start < until && end > from).map(([start, end]) => {
      const first = starts.findLastIndex((at) => at <= start);
      const last = starts.findLastIndex((at) => at < end);
      return new StaticRange({
        startContainer: pieces[first]!, startOffset: start - starts[first]!,
        endContainer: pieces[last]!, endOffset: end - starts[last]!,
      });
    });
  }

  /** The pieces before or after `text`, nearest first, up to the end of the line. */
  private beside(text: Text, box: Element, after: boolean): Text[] {
    const found: Text[] = [];
    const walker = document.createTreeWalker(box, NodeFilter.SHOW_TEXT);
    walker.currentNode = text;
    let length = 0;
    let piece = text;
    // A line that ends inside `text` or a piece ends the search there.
    while (length < REACH && !(after ? piece.data.endsWith("\n") : piece.data.startsWith("\n"))) {
      const next = (after ? walker.nextNode() : walker.previousNode()) as Text | null;
      if (!next) break;
      piece = next;
      length += piece.length;
      found.push(piece);
      if (piece.data.includes("\n")) break;
    }
    return found;
  }

  /** Whether `text` is half of a file name with a name across its middle: the halves are covered whole. */
  private halved(text: Text, parent: Element | null): boolean {
    const [first, , second] = parent?.closest(HALVES)?.querySelectorAll("[data-truncate-content]") ?? [];
    if (!first || !second) return false;
    const border = first.textContent!.length;
    return this.match(`${first.textContent}${second.textContent}`)
      .some(([start, end]) => start < border && end > border);
  }

  /** A field's value is no text of the document: the whole field is covered,
   *  a text area only until the person writes in it (personal.css). */
  private field(field: Field): void {
    field.toggleAttribute("data-personal-value", this.match(field.value).length > 0);
  }
}

let cover: Cover | null = null;

/** The names to cover from now on; kept for the next start and the App's other windows. */
export function setPersonalNames(names: readonly string[]): void {
  const text = JSON.stringify([...new Set(names)]);
  if (text === JSON.stringify(storedNames())) return;
  try { localStorage.setItem(NAMES_KEY, text); } catch { /* they still hold for this window */ }
  cover?.names(wantedNames());
}

/** Cover while hiding is on, here and as the other windows switch it. Returns the stop. */
export function startPersonalCover(): () => void {
  const follow = () => {
    const wanted = interfaceView().hidePersonal && coversText();
    if (wanted && !cover) cover = new Cover(wantedNames());
    if (!wanted && cover) {
      cover.stop();
      cover = null;
    }
    if (!interfaceView().hidePersonal) {
      try { localStorage.removeItem(NAMES_KEY); } catch { /* nothing kept */ }
    }
  };
  const onStorage = (event: StorageEvent) => {
    if (event.key === NAMES_KEY && event.newValue !== null) cover?.names(wantedNames());
  };
  follow();
  const off = subscribeInterfaceView(follow);
  const offProfile = subscribeUserProfile(() => cover?.names(wantedNames()));
  window.addEventListener("storage", onStorage);
  return () => {
    off();
    offProfile();
    window.removeEventListener("storage", onStorage);
    cover?.stop();
    cover = null;
  };
}
