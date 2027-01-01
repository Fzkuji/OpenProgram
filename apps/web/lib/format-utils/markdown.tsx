"use client";

import { memo, useEffect, useMemo, useRef } from "react";
import { marked as npmMarked, Marked, type Tokens } from "marked";
import { typesetMath } from "@/lib/runtime-bridge/dom/markdown-render";
import { renderMermaidLazily } from "@/lib/chat/markdown/mermaid-lazy";
import { createDocumentMarkdown } from "./document-markdown";
import { proseMarkdown } from "@/lib/markdown/prose";
import { mathMarkdown } from "@/lib/markdown/math";

// Markdown + KaTeX rendering. Mirrors `renderMd()` and
// `renderMathInChat()` from apps/web/public/js/shared/helpers.js.
// Both libraries are build-time imports so offline and strict-CSP behavior
// matches the normal online path.

/** Maps a local document image to its authorized URL. Null rejects an
 * untrusted document image; the legacy trusted path retains its fallback. */
export type MarkdownImageResolver = (src: string) => string | null;

const VOID_HTML_TAGS = new Set([
  "area", "base", "br", "col", "embed", "hr", "img", "input",
  "link", "meta", "param", "source", "track", "wbr",
]);

const CHUNK_CHAR_THRESHOLD = 12_000;
const BLOCKS_PER_CHUNK = 24;

function imageResolvingMarked(resolveImage: MarkdownImageResolver): Marked {
  return new Marked(...proseMarkdown, mathMarkdown, {
    walkTokens(token) {
      if (token.type !== "image") return;
      const image = token as Tokens.Image;
      image.href = resolveImage(image.href) ?? image.href;
    },
  });
}

/** Markdown to inner HTML (without the outer `.md-rendered` wrapper).
 *  Formulas are found by the lexer and come out as `.md-math` elements holding
 *  their escaped source (lib/markdown/math.ts). */
function markdownToInnerHtml(src: string, escapeRawHtml?: boolean, parser?: Marked): string {
  const s = typeof src === "string" ? src : String(src ?? "");
  if (escapeRawHtml) {
    const documentParser = parser ?? createDocumentMarkdown();
    return documentParser.parse(s, { breaks: true, async: false }) as string;
  }

  // Formulas are tokens of the shared marked (lib/markdown/math.ts).
  if (parser) {
    return parser.parse(s, { breaks: true, async: false }) as string;
  }
  return npmMarked.parse(s, { breaks: true }) as string;
}

/** Split rendered Markdown HTML into balanced top-level block groups so large
 *  documents can apply `content-visibility: auto` per chunk without breaking
 *  footnotes, link definitions, or heading key uniqueness. */
export function splitMarkdownHtmlChunks(innerHtml: string, blocksPerChunk = BLOCKS_PER_CHUNK): string[] {
  const len = innerHtml.length;
  if (len === 0) return [innerHtml];

  const chunks: string[] = [];
  let chunkStart = 0;
  let depth = 0;
  let blocks = 0;
  let i = 0;

  while (i < len) {
    const lt = innerHtml.indexOf("<", i);
    if (lt === -1) break;

    // Skip HTML comments (`<!-- ... -->`).
    if (innerHtml.startsWith("<!--", lt)) {
      const endComment = innerHtml.indexOf("-->", lt + 4);
      i = endComment === -1 ? len : endComment + 3;
      continue;
    }

    // Advance to the closing `>`, honoring quoted attribute values.
    let gt = lt + 1;
    let quote = 0;
    while (gt < len) {
      const ch = innerHtml.charCodeAt(gt);
      if (quote) {
        if (ch === quote) quote = 0;
      } else if (ch === 34 || ch === 39) {
        quote = ch;
      } else if (ch === 62) {
        break;
      }
      gt++;
    }
    if (gt >= len) break;

    const firstChar = innerHtml.charCodeAt(lt + 1);
    if (firstChar === 47) {
      // Closing tag `</tag>`
      if (depth > 0) depth--;
      if (depth === 0) {
        blocks++;
        if (blocks >= blocksPerChunk) {
          const cut = gt + 1;
          chunks.push(innerHtml.slice(chunkStart, cut));
          chunkStart = cut;
          blocks = 0;
        }
      }
    } else if ((firstChar >= 65 && firstChar <= 90) || (firstChar >= 97 && firstChar <= 122)) {
      // Opening tag `<tag ...>`
      let nameEnd = lt + 2;
      while (nameEnd < gt) {
        const c = innerHtml.charCodeAt(nameEnd);
        if (
          (c >= 65 && c <= 90) || (c >= 97 && c <= 122) ||
          (c >= 48 && c <= 57) || c === 45 || c === 58
        ) {
          nameEnd++;
        } else {
          break;
        }
      }
      const tagName = innerHtml.slice(lt + 1, nameEnd).toLowerCase();
      const selfClosing = innerHtml.charCodeAt(gt - 1) === 47 || VOID_HTML_TAGS.has(tagName);
      if (selfClosing) {
        if (depth === 0 && tagName === "hr") {
          blocks++;
          if (blocks >= blocksPerChunk) {
            const cut = gt + 1;
            chunks.push(innerHtml.slice(chunkStart, cut));
            chunkStart = cut;
            blocks = 0;
          }
        }
      } else {
        depth++;
      }
    }
    i = gt + 1;
  }

  if (chunkStart < len) {
    const tail = innerHtml.slice(chunkStart);
    if (tail.trim().length > 0 || chunks.length === 0) {
      chunks.push(tail);
    } else if (chunks.length > 0) {
      chunks[chunks.length - 1] += tail;
    }
  }

  return chunks.length > 0 ? chunks : [innerHtml];
}

/** Typeset the formulas in a container. Each `.md-math` element is marked
 * `data-math-rendered`, so streaming updates don't re-render it. */
export function renderMathIn(el: HTMLElement): void {
  typesetMath(el);
  renderMermaidLazily(el);
}

export interface MarkdownProps {
  source: string;
  escapeRawHtml?: boolean;
  resolveImage?: MarkdownImageResolver;
  /** With escapeRawHtml: Obsidian's highlights, tags and wikilinks (callouts are always on). */
  obsidian?: boolean;
  /** With escapeRawHtml: false shows an image of another site as a link to it. */
  remoteImages?: boolean;
  /** Split large documents into `content-visibility: auto` block chunks for
   *  fast open and 120Hz scrolling without breaking footnotes or heading keys. */
  chunked?: boolean;
}

/** Render a markdown + LaTeX string. Produces the same DOM shape
 * (`<span class="md-rendered">...</span>`) the legacy CSS targets.
 *
 * `escapeRawHtml` is for untrusted sources (e.g. arbitrary repo .md files
 * in the files panel): HTML/math remain escaped and destinations follow
 * the document URL policy. Callers rendering user, model or file-authored text
 * must opt into this policy. The unset legacy mode preserves raw HTML;
 * use it only with an explicit trusted-markup contract. */
export const Markdown = memo(function Markdown({
  source,
  escapeRawHtml,
  resolveImage,
  obsidian,
  remoteImages = true,
  chunked = false,
}: MarkdownProps) {
  const ref = useRef<HTMLDivElement>(null);
  const parser = useMemo(() => escapeRawHtml ? createDocumentMarkdown(resolveImage, obsidian, remoteImages)
    : resolveImage ? imageResolvingMarked(resolveImage) : undefined,
    [resolveImage, escapeRawHtml, obsidian, remoteImages]);

  const rendered = useMemo(() => {
    const inner = markdownToInnerHtml(source, escapeRawHtml, parser);
    const split = chunked && inner.length > CHUNK_CHAR_THRESHOLD ? splitMarkdownHtmlChunks(inner) : null;
    const chunks = split && split.length > 1 ? split : null;
    const html = chunks ? null : `<span class="md-rendered">${inner}</span>`;
    const hasMathOrMermaid = inner.includes("md-math") || inner.includes("language-mermaid");
    return { html, chunks, hasMathOrMermaid };
  }, [source, escapeRawHtml, parser, chunked]);

  // KaTeX draws the formulas into the DOM after marked has produced HTML.
  // Explicit `[rendered]` deps ensure we only scan when parsed HTML actually
  // changes, and skip scanning chunks that contain neither math nor Mermaid.
  useEffect(() => {
    const host = ref.current;
    if (!host) return;
    if (rendered.chunks) {
      if (!rendered.hasMathOrMermaid) return;
      const children = host.children;
      for (let idx = 0; idx < rendered.chunks.length; idx++) {
        const chunkHtml = rendered.chunks[idx];
        if (!chunkHtml.includes("md-math") && !chunkHtml.includes("language-mermaid")) continue;
        const child = children[idx];
        if (child instanceof HTMLElement) renderMathIn(child);
      }
      return;
    }
    if (rendered.hasMathOrMermaid) {
      renderMathIn(host);
    }
  }, [rendered]);

  if (rendered.chunks) {
    return (
      <div ref={ref} style={{ display: "contents" }}>
        {rendered.chunks.map((chunkHtml, index) => (
          <div
            key={index}
            className="md-rendered"
            data-md-chunk={String(index)}
            style={{
              contentVisibility: "auto",
              containIntrinsicSize: "auto 640px",
              contain: "layout style",
            }}
            dangerouslySetInnerHTML={{ __html: chunkHtml }}
          />
        ))}
      </div>
    );
  }

  // `dangerouslySetInnerHTML` is intentional — the HTML comes from our
  // own marked invocation. Note marked does NOT sanitize: raw HTML in
  // the markdown body passes straight through to the DOM. Callers with
  // untrusted input must set `escapeRawHtml`, which uses the separate
  // document parser for raw HTML, math and URL policy enforcement.
  return (
    <div
      ref={ref}
      style={{ display: "contents" }}
      dangerouslySetInnerHTML={{ __html: rendered.html ?? "" }}
    />
  );
});
