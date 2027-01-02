import katex from "katex";
import { marked as npmMarked, type MarkedExtension } from "marked";
import markedFootnote from "marked-footnote";
import { formulaSource, mathMarkdown } from "../../markdown/math.ts";
import { proseMarkdown } from "../../markdown/prose.ts";

// The shared `marked` singleton (chat, memory, file previews) reads Chinese
// prose the way readers expect (../../markdown/prose.ts) and finds formulas
// as tokens (../../markdown/math.ts).
// It also renders GFM footnotes (`[^1]`) instead of a dead link.
npmMarked.use(...proseMarkdown, mathMarkdown);
// Its types name the workspace root's older `marked`; the extension itself
// works with any marked from 7 on.
npmMarked.use(markedFootnote() as unknown as MarkedExtension);

/** Tags dropped whole (contents included) when they appear in rendered
 *  markdown. `<script>` inserted via innerHTML never executes, but the
 *  rest of these do their damage without a parser run. */
const DROP_TAGS = new Set([
  "SCRIPT", "IFRAME", "OBJECT", "EMBED", "LINK", "META", "BASE", "FORM",
  "STYLE", "NOSCRIPT", "TEMPLATE", "SVG", "MATH",
]);

/** SVG and MathML have their own executable/linking surfaces, including
 *  SMIL attributes that can mutate a safe-looking link after sanitization.
 *  Chat markdown does not need either namespace, so drop those subtrees. */
const DROP_NAMESPACES = new Set([
  "http://www.w3.org/2000/svg",
  "http://www.w3.org/1998/Math/MathML",
]);

/** Attribute values that may carry a URL. Anything resolving to a
 *  script-ish scheme is stripped. */
const URL_ATTRS = new Set(["href", "src", "xlink:href", "action", "formaction"]);

/** `C:\`, which marked writes as `C:%5C`, and `C:/` start a Windows path; no
 *  scheme has one letter. The link's own handler looks the file up. */
const SAFE_URL = /^(?:https?:|mailto:|tel:|data:image\/(?:png|jpe?g|gif|webp|svg\+xml);|#|\/(?!\/)|[a-z]:(?:[\\/]|%5c)|[^:/?#\s\x00-\x1f]+(?:\/|\.[a-z0-9_-]{1,16}(?:[/?#]|$)))/i;

/** Classes emitted by our own markdown / memory extensions; raw HTML classes
 *  (including arbitrary Tailwind utilities like `sticky`, `fixed`, `z-40`,
 *  `flex`) are stripped so pasted/imported HTML cannot hijack chat layout. */
const ALLOWED_CLASSES = new Set([
  "md-math",
  "md-p-code",
  "md-task-item",
  "md-task-checked",
  "callout",
  "callout-title",
  "callout-content",
  "footnotes",
  "sr-only",
  "footnote-ref",
  "footnote-backref",
  "wikilink",
]);
const SAFE_CODE_CLASS = /^language-[a-z0-9_+-]+$/i;
const SAFE_TABLE_ALIGN = /^\s*text-align\s*:\s*(?:left|right|center|justify)\s*;?\s*$/i;
const SAFE_FOOTNOTE_ID = /^(?:fn|fnref|footnote|footnote-ref|footnote-label)(?:-[\w-]+)?$/i;
const SAFE_BLOCK_ID = /^\^[A-Za-z0-9][A-Za-z0-9-]*$/;

/** Strip anything executable out of parsed markdown, as well as author-supplied
 *  `style`, layout `class` utilities, and arbitrary `id`s that could overlap or
 *  break the host transcript viewport.
 *
 *  marked does NOT sanitize: raw HTML in the source passes straight to
 *  the DOM. Tool, file, MCP, and channel content can all reach this path.
 *  Parse into a detached template and inspect actual elements and attributes
 *  before any rendered markup reaches the chat DOM. */
export function sanitizeHtml(html: string): string {
  if (typeof document === "undefined") return html;
  const tpl = document.createElement("template");
  tpl.innerHTML = html;
  const walk = (root: ParentNode): void => {
    for (const el of Array.from(root.querySelectorAll("*"))) {
      if (DROP_TAGS.has(el.tagName) || DROP_NAMESPACES.has(el.namespaceURI ?? "")) {
        el.remove();
        continue;
      }
      for (const attr of Array.from(el.attributes)) {
        const name = attr.name.toLowerCase();
        if (name.startsWith("on")) {
          el.removeAttribute(attr.name);
          continue;
        }
        if (URL_ATTRS.has(name) && !SAFE_URL.test(attr.value.trim())) {
          el.removeAttribute(attr.name);
          continue;
        }
        if (name === "style") {
          if (!((el.tagName === "TD" || el.tagName === "TH") && SAFE_TABLE_ALIGN.test(attr.value))) {
            el.removeAttribute(attr.name);
          }
          continue;
        }
        if (name === "class") {
          if (el.getAttribute("data-origin") === "person" && el.getAttribute("data-slot") === "badge") {
            continue;
          }
          const kept = attr.value
            .split(/\s+/)
            .filter((tok) => tok && (ALLOWED_CLASSES.has(tok) || (el.tagName === "CODE" && SAFE_CODE_CLASS.test(tok))));
          if (kept.length === 0) {
            el.removeAttribute(attr.name);
          } else {
            el.setAttribute("class", kept.join(" "));
          }
          continue;
        }
        if (name === "id") {
          const keepsFootnoteId = SAFE_FOOTNOTE_ID.test(attr.value);
          const keepsBlockId = el.hasAttribute("data-block-id") && SAFE_BLOCK_ID.test(attr.value);
          if (!keepsFootnoteId && !keepsBlockId) {
            el.removeAttribute(attr.name);
          }
        }
      }
    }
  };
  walk(tpl.content);
  // Stamp static layout classes that replace runtime CSS `:has()` rules in
  // `bubbles.css` (`p:has(> code)` and `li:has(> input[type="checkbox"])`)
  // once during cached markdown sanitization rather than per resize frame.
  for (const el of Array.from(tpl.content.querySelectorAll("p, li"))) {
    if (el.tagName === "P") {
      for (const child of Array.from(el.children)) {
        if (child.tagName === "CODE") {
          el.classList.add("md-p-code");
          break;
        }
      }
      continue;
    }
    const first = el.firstElementChild;
    const candidate = first?.tagName === "P" ? first.firstElementChild : first;
    if (
      candidate?.tagName === "INPUT"
      && (candidate.getAttribute("type") ?? "").toLowerCase() === "checkbox"
    ) {
      el.classList.add("md-task-item");
      if (candidate.hasAttribute("checked")) el.classList.add("md-task-checked");
    }
  }
  const sanitized = document.createElement("div");
  sanitized.append(tpl.content);
  return sanitized.innerHTML;
}

// Bound retained source and sanitized HTML, including large tool/file content.
const MD_CACHE_MAX = 256;
const MD_CACHE_BYTES = 8 * 1024 * 1024;
let mdCacheBytes = 0;
const mdCache = new Map<string, string>();

/** `cache: false` is for one-off sources, such as the open tail of a
 *  streaming reply, which would only evict entries that get reused. */
export function renderMd(s: unknown, { cache = true }: { cache?: boolean } = {}): string {
  if (typeof s !== "string") s = String(s ?? "");
  const src = s as string;
  const hit = cache ? mdCache.get(src) : undefined;
  if (hit !== undefined) {
    mdCache.delete(src);
    mdCache.set(src, hit);
    return hit;
  }
  // Formulas come out as `.md-math` elements holding their escaped source,
  // which typesetFormulas() hands to KaTeX.
  const html = sanitizeHtml(npmMarked.parse(src, { breaks: true }) as string);
  const out = '<span class="md-rendered">' + html + "</span>";
  const cost = 2 * (src.length + out.length);
  if (cache && cost <= MD_CACHE_BYTES) {
    while (mdCache.size && (mdCache.size >= MD_CACHE_MAX || mdCacheBytes + cost > MD_CACHE_BYTES)) {
      const oldest = mdCache.keys().next().value!;
      mdCacheBytes -= 2 * (oldest.length + mdCache.get(oldest)!.length);
      mdCache.delete(oldest);
    }
    mdCache.set(src, out);
    mdCacheBytes += cost;
  }
  return out;
}

export function typesetMath(root: ParentNode): void {
  if (typeof document === "undefined") return;
  // Only the formulas the lexer found are typeset; text is never scanned
  // for dollars. The selector skips typeset ones itself: this runs on every
  // chat resize, and a pane drag resizes the chat every frame.
  root.querySelectorAll<HTMLElement>(".md-math:not([data-math-rendered])").forEach((el) => {
    const { tex, display } = formulaSource(el.textContent ?? "");
    el.dataset.mathSource = el.textContent ?? "";
    try {
      katex.render(tex, el, { displayMode: display || el.dataset.display === "true", throwOnError: false });
    } catch {
      // A formula KaTeX cannot draw keeps its source.
    }
    el.dataset.mathRendered = "1";
  });
}

export function renderMathInChat(): void {
  typesetMath(document);
}
