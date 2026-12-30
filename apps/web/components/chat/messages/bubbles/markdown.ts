/**
 * Markdown → HTML for chat bubbles.
 *
 * Delegates to the shared `renderMd` (runtime-bridge/dom/markdown-render) so React
 * bubbles render byte-for-byte identically to every other renderer —
 * no second markdown engine. Falls back to escaped plain text on SSR,
 * where `renderMd` would touch `window`.
 */
import { codeCard } from "@/lib/chat/markdown/code-card";
import { Marked } from "marked";
import { renderMd, sanitizeHtml } from "@/lib/runtime-bridge/dom/markdown-render";
import { proseMarkdown } from "@/lib/markdown/prose";
import {
  A2UI_LANG,
  A2UI_PARTIAL_LANG,
  a2uiPending,
  markOpenA2uiFence,
  renderA2ui,
  unescapeHtml,
} from "@/lib/chat/markdown/a2ui";
import {
  CAROUSEL_LANG,
  CAROUSEL_PARTIAL_LANG,
  carouselPending,
  markOpenCarouselFence,
  renderCarousel,
  selectCarouselSlide,
} from "@/lib/chat/markdown/carousel";
import { extractDirectives, withDirectives } from "@/lib/chat/markdown/directives";
import { stripProviderMarkers } from "@/lib/chat/markdown/provider-markers";
import { markOpenVisualFence, withVisuals } from "@/lib/chat/markdown/visual";
import { fileName, imageSrcPath, localPathHref, mediaKindForPath } from "@/lib/files/prose-file-paths";

const MAX_CAROUSEL_DEPTH = 2;

export function renderMarkdown(
  src: string,
  { cache = true, deferLocalImages = false }: { cache?: boolean; deferLocalImages?: boolean } = {},
): string {
  const cleaned = stripProviderMarkers(src);
  if (typeof window === "undefined") return escapeHtml(cleaned);
  try {
    return renderMarkdownPipeline(cleaned, cache, deferLocalImages, 0);
  } catch {
    return escapeHtml(cleaned);
  }
}

function renderMarkdownPipeline(src: string, cache: boolean, deferLocalImages: boolean, depth: number): string {
  const prepared = markOpenCarouselFence(markOpenVisualFence(markOpenA2uiFence(src)));
  const { text: withPlaceholders, directives } = extractDirectives(prepared);
  let out = renderMd(normalizeFileLinks(withPlaceholders), { cache });
  out = withA2ui(out);
  out = withVisuals(out);
  if (depth < MAX_CAROUSEL_DEPTH) {
    out = withCarousel(out, (slide) => unwrapRenderedRoot(renderMarkdownPipeline(slide, cache, false, depth + 1)));
  }
  out = withDirectives(out, directives);
  out = withRemoteMedia(out);
  if (depth === 0) {
    out = withCodeChrome(out, cache);
    out = withTableScroll(out);
    if (deferLocalImages) out = withDeferredLocalImages(out);
  }
  return out;
}

function unwrapRenderedRoot(html: string): string {
  const prefix = '<span class="md-rendered">';
  const suffix = "</span>";
  if (html.startsWith(prefix) && html.endsWith(suffix)) {
    return html.slice(prefix.length, -suffix.length);
  }
  return html;
}

const FILE_SCHEME_LINK = /^\]\(\s*(<)?(?:file:\/\/(?:localhost)?|sandbox:\/\/localhost|sandbox:\/\/|sandbox:)(?:\/(?=[A-Za-z]:[\\/])|(?=[A-Za-z]:[\\/])|(\/(?!\/)))/i;
const FENCE_OPEN = /^[ ]{0,3}(`{3,}|~{3,})/;

/** Rewrite Markdown `[text](file:///abs/path)` and `[text](sandbox:/abs/path)`
 *  links (and `![alt](...)` media) to root-relative `/abs/path`, and Windows
 *  drive forms to `C:/path`, before `renderMd` sanitizes URLs. Skips fenced
 *  code blocks and inline backtick code spans so `ProseFileLinks` can confirm
 *  and style them without allowing raw HTML `<a href="file://...">` or
 *  `<a href="sandbox:...">`. */
function normalizeFileLinks(src: string): string {
  if (!/(?:file:\/\/|sandbox:)/i.test(src)) return src;
  const lines = src.split("\n");
  const out: string[] = [];
  let fenceChar = "";
  let fenceLen = 0;

  for (const line of lines) {
    if (fenceChar) {
      out.push(line);
      const trimmed = line.trim();
      if (
        trimmed.length >= fenceLen &&
        trimmed.startsWith(fenceChar.repeat(fenceLen)) &&
        new RegExp(`^\\${fenceChar}{${fenceLen},}\\s*$`).test(trimmed)
      ) {
        fenceChar = "";
        fenceLen = 0;
      }
      continue;
    }
    const open = FENCE_OPEN.exec(line);
    if (open) {
      fenceChar = open[1][0];
      fenceLen = open[1].length;
      out.push(line);
      continue;
    }
    out.push(normalizeLineFileLinks(line));
  }
  return out.join("\n");
}

function normalizeLineFileLinks(line: string): string {
  if (!/(?:file:\/\/|sandbox:)/i.test(line)) return line;
  let result = "";
  let i = 0;
  while (i < line.length) {
    if (line[i] === "`") {
      let ticks = 1;
      while (line[i + ticks] === "`") ticks++;
      const close = findClosingTicks(line, i + ticks, ticks);
      if (close !== -1) {
        result += line.slice(i, close + ticks);
        i = close + ticks;
        continue;
      }
      result += line.slice(i, i + ticks);
      i += ticks;
      continue;
    }
    if (line[i] === "]" && line[i + 1] === "(") {
      const m = FILE_SCHEME_LINK.exec(line.slice(i));
      if (m) {
        result += `](${m[1] ?? ""}${m[2] ?? ""}`;
        i += m[0].length;
        continue;
      }
    }
    result += line[i++];
  }
  return result;
}

function findClosingTicks(line: string, start: number, count: number): number {
  let i = start;
  while (i < line.length) {
    if (line[i] === "`") {
      let run = 1;
      while (line[i + run] === "`") run++;
      if (run === count) return i;
      i += run;
      continue;
    }
    i++;
  }
  return -1;
}

const CAROUSEL_BLOCK = new RegExp(
  `<pre><code class="language-(${CAROUSEL_LANG}|${CAROUSEL_PARTIAL_LANG})">([\\s\\S]*?)<\\/code><\\/pre>`,
  "g",
);

/** Swap ````carousel fences for multi-slide carousel markup
 *  (lib/chat/markdown/carousel.ts). Unfinished fences show a quiet skeleton;
 *  empty blocks stay literal code blocks. */
function withCarousel(html: string, renderSlide: (markdown: string) => string): string {
  if (!html.includes(`language-${CAROUSEL_LANG}`)) return html;
  return html.replace(CAROUSEL_BLOCK, (block, lang: string, body: string) => {
    if (lang === CAROUSEL_PARTIAL_LANG) return carouselPending();
    return renderCarousel(unescapeHtml(body), renderSlide) ?? block;
  });
}

function remoteMediaLabel(src: string, alt: string): string {
  if (alt.trim()) return alt.trim();
  try {
    const pathname = new URL(src).pathname;
    return fileName(decodeURIComponent(pathname));
  } catch {
    return fileName(src);
  }
}

/** Upgrade remote `http(s)://` video and audio markdown `<img>` tags into
 *  native `<video>` / `<audio>` players inside `.md-file-media` figures. */
function withRemoteMedia(html: string): string {
  if (!html.includes("<img")) return html;
  const tpl = document.createElement("template");
  tpl.innerHTML = html;
  let changed = false;
  for (const img of Array.from(tpl.content.querySelectorAll<HTMLImageElement>("img[src]"))) {
    const src = (img.getAttribute("src") ?? "").trim();
    if (!/^https?:\/\//i.test(src)) continue;
    const kind = mediaKindForPath(src);
    if (!kind) continue;

    const doc = img.ownerDocument;
    const alt = img.getAttribute("alt") ?? "";
    const label = remoteMediaLabel(src, alt);
    const figure = doc.createElement("figure");
    figure.className = `md-file-media md-file-${kind}`;

    const player = doc.createElement(kind);
    player.className = `md-file-${kind}-player`;
    player.setAttribute("controls", "");
    player.setAttribute("preload", "metadata");
    if (kind === "video") player.setAttribute("playsinline", "");
    player.setAttribute("src", src);
    if (alt.trim()) player.setAttribute("aria-label", alt.trim());

    const caption = doc.createElement("figcaption");
    caption.className = "md-file-media-caption";
    const link = doc.createElement("a");
    link.className = "md-file-media-open";
    link.setAttribute("href", src);
    link.setAttribute("target", "_blank");
    link.setAttribute("rel", "noopener noreferrer");
    const title = doc.createElement("span");
    title.className = "md-file-media-title";
    title.textContent = label;
    link.append(title);
    caption.append(link);

    figure.append(player, caption);
    img.replaceWith(figure);
    changed = true;
  }
  if (!changed) return html;
  const host = document.createElement("div");
  host.append(tpl.content);
  return host.innerHTML;
}

/** Defer local-looking image `src` attributes to `data-local-src` so the
 *  browser does not fire premature 404s before `ProseFileLinks` resolves them. */
function withDeferredLocalImages(html: string): string {
  if (!html.includes("<img")) return html;
  const tpl = document.createElement("template");
  tpl.innerHTML = html;
  let changed = false;
  for (const img of Array.from(tpl.content.querySelectorAll<HTMLImageElement>("img[src]"))) {
    const src = img.getAttribute("src") ?? "";
    if (!imageSrcPath(src)) continue;
    img.setAttribute("data-local-src", src);
    img.removeAttribute("src");
    img.classList.add("md-local-img-pending");
    changed = true;
  }
  if (!changed) return html;
  const host = document.createElement("div");
  host.append(tpl.content);
  return host.innerHTML;
}

/** Text inside an A2UI surface is model-written markdown with no raw
 *  HTML: tags show as text, and the result is sanitized like any bubble. */
const a2uiMarked = new Marked(...proseMarkdown, {
  breaks: true,
  renderer: {
    html(token) {
      return escapeHtml(token.text);
    },
  },
});

function a2uiText(markdown: string, inline: boolean): string {
  const html = inline
    ? a2uiMarked.parseInline(markdown, { async: false }) as string
    : a2uiMarked.parse(markdown, { async: false }) as string;
  return sanitizeHtml(html);
}

const A2UI_BLOCK = new RegExp(
  `<pre><code class="language-(${A2UI_LANG}|${A2UI_PARTIAL_LANG})">([\\s\\S]*?)<\\/code><\\/pre>`,
  "g",
);

/** Swap ```a2ui fences for the surface they describe (lib/chat/markdown/a2ui.ts).
 *  A finished block that does not parse stays a code block; one still
 *  streaming shows a skeleton until its JSON is complete. */
function withA2ui(html: string): string {
  if (!html.includes(`language-${A2UI_LANG}`)) return html;
  return html.replace(A2UI_BLOCK, (block, lang: string, body: string) => {
    const surface = renderA2ui(unescapeHtml(body), a2uiText);
    if (surface) return surface;
    if (lang === A2UI_PARTIAL_LANG) return a2uiPending();
    return block;
  });
}

/** User-authored text can arrive from external channels, so raw HTML in
 *  it is shown as text (not parsed) and the result is sanitized like any
 *  other rendered markdown. Formulas stay literal; this path is for prose,
 *  lists and code. */
const userMarked = new Marked(...proseMarkdown, {
  breaks: true,
  renderer: {
    html(token) {
      return escapeHtml(token.text);
    },
  },
});
const userCache = new Map<string, string>();

export function renderUserMarkdown(src: string): string {
  if (typeof window === "undefined") return escapeHtml(src);
  const hit = userCache.get(src);
  if (hit !== undefined) return hit;
  let out: string;
  try {
    out = '<span class="md-rendered">'
      + withTableScroll(withCodeChrome(sanitizeHtml(userMarked.parse(src, { async: false }) as string)))
      + "</span>";
  } catch {
    out = escapeHtml(src);
  }
  if (userCache.size >= 500) userCache.delete(userCache.keys().next().value!);
  userCache.set(src, out);
  return out;
}

/** Wrap each table in its scroll container, so the table can span the
 *  column (marked emits a bare <table>, and a table that scrolls itself
 *  has to be display:block, which shrinks it to its content). */
function withTableScroll(html: string): string {
  if (!html.includes("<table")) return html;
  return html.replace(/<table>/g, '<div class="md-table"><table>').replace(/<\/table>/g, "</table></div>");
}

const chromeCache = new Map<string, string>();
const CHROME_CACHE_MAX = 200;

/** Draw each fenced code block as a code card (lib/chat/markdown/code-card.ts).
 *  Runs on already-sanitized HTML; code bodies are escaped by marked, so
 *  `</code></pre>` only ever closes a real block. */
function withCodeChrome(html: string, cache = true): string {
  if (!html.includes("<pre><code")) return html;
  // Cache the highlighted result per rendered HTML string; a streaming
  // reply's open tail changes every delta and is not cached.
  const hit = cache ? chromeCache.get(html) : undefined;
  if (hit !== undefined) return hit;
  const out = html
    .replace(/<pre><code(?: class="language-([^"]*)")?>([\s\S]*?)<\/code><\/pre>/g, (_m, lang: string | undefined, body: string) => codeCard(lang, body));
  if (!cache) return out;
  if (chromeCache.size >= CHROME_CACHE_MAX) chromeCache.delete(chromeCache.keys().next().value!);
  chromeCache.set(html, out);
  return out;
}

if (typeof document !== "undefined") {
  // A link in rendered prose to a local file is not a page of the app:
  // stop it before the shell's router takes the path as a route. The
  // reply's own handler opens the file (prose-file-links.tsx).
  document.addEventListener("click", (event) => {
    const target = event.target as Element | null;
    const anchor = typeof target?.closest === "function" ? target.closest<HTMLAnchorElement>(".md-rendered a[href]") : null;
    if (anchor && localPathHref(anchor.getAttribute("href") ?? "")) event.preventDefault();
  }, true);
  document.addEventListener("click", (event) => {
    const target = event.target as Element | null;
    const tab = typeof target?.closest === "function" ? target.closest<HTMLElement>(".a2ui-tab") : null;
    if (tab) {
      selectA2uiTab(tab);
      return;
    }
    const carouselCtrl = typeof target?.closest === "function"
      ? target.closest<HTMLElement>("[data-carousel-nav], [data-carousel-goto]")
      : null;
    if (carouselCtrl) {
      selectCarouselSlide(carouselCtrl);
      return;
    }
    // A footnote link and its way back move within their own reply: every
    // reply numbers its notes from 1, so a page-wide #footnote-1 could
    // land in another one, and the hash would change the App's URL.
    const note = typeof target?.closest === "function"
      ? target.closest<HTMLAnchorElement>("a[data-footnote-ref], a[data-footnote-backref]")
      : null;
    if (note) {
      event.preventDefault();
      const id = note.getAttribute("href")?.slice(1) ?? "";
      const dest = Array.from(note.closest(".md-rendered")?.querySelectorAll<HTMLElement>("[id]") ?? []).find(el => el.id === id);
      dest?.scrollIntoView({ block: "center", behavior: "smooth" });
      return;
    }
  });
}

/** A2UI Tabs render as static markup; the bar's buttons only toggle which
 *  panel of their own Tabs component is shown. */
function selectA2uiTab(tab: HTMLElement): void {
  const tabs = tab.closest(".a2ui-tabs");
  if (!tabs) return;
  const index = Number(tab.dataset.a2uiTab);
  const bar = Array.from(tabs.querySelectorAll<HTMLElement>(":scope > .a2ui-tab-bar > .a2ui-tab"));
  const panels = Array.from(tabs.querySelectorAll<HTMLElement>(":scope > .a2ui-tab-panel"));
  bar.forEach((b, i) => b.setAttribute("aria-selected", String(i === index)));
  panels.forEach((p, i) => { p.hidden = i !== index; });
}

/** Compatibility hook retained for callers that used to wait for CDN marked. */
export function useMarkdownReady(): boolean {
  return true;
}

/** SSR/no-`marked` fallback escape. Deliberately NOT
 *  `runtime-bridge/dom/markdown-render.escHtml` — that one escapes via
 *  `document.createElement`, and the only callers here are the two
 *  branches where the DOM is unavailable or `renderMd` just threw. */
function escapeHtml(s: string): string {
  return s.replace(
    /[&<>"']/g,
    (c) =>
      ({
        "&": "&amp;",
        "<": "&lt;",
        ">": "&gt;",
        '"': "&quot;",
        "'": "&#39;",
      })[c] as string,
  );
}
