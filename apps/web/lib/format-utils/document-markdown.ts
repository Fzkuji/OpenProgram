import { decodeHTMLAttribute } from "entities";
import { Marked, type MarkedExtension } from "marked";
import markedFootnote from "marked-footnote";
import { codeCard } from "@/lib/chat/markdown/code-card";
import { proseMarkdown } from "@/lib/markdown/prose";
import { mathMarkdown } from "@/lib/markdown/math";
import { markdownTokenDestination } from "@/lib/files/markdown-paths";
import { obsidianExtensions, sectionKey } from "./obsidian-document";
import { translateText } from "@/lib/i18n";

function escapeHtml(value: string): string {
  return value.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

/** A parser for untrusted documents: raw HTML shows as text, links and
 *  images follow the document URL policy, footnotes are GFM's, and fenced
 *  code is a code card (mermaid ones become diagrams). `obsidian` adds
 *  Obsidian's reading-view syntax (highlights, tags, comments, block IDs,
 *  wikilinks) for file previews; callouts come with proseMarkdown. Without
 *  `remoteImages` an image of another site is a link to it: loading it would
 *  tell that site who reads the text, and when. */
export function createDocumentMarkdown(resolveImage?: (src: string) => string | null, obsidian = false, remoteImages = true): Marked {
  const headings = new Set<string>();
  // Its types name the workspace root's older `marked`.
  return new Marked(...proseMarkdown, mathMarkdown, markedFootnote({ backRefLabel: translateText("Back to reference", "返回引用处") }) as unknown as MarkedExtension, {
    hooks: { preprocess(source) { headings.clear(); return source; } },
    extensions: obsidian ? obsidianExtensions(resolveImage) ?? [] : [],
    renderer: {
      heading(token) {
        const label = this.parser.parseInline(token.tokens);
        const text = decodeHTMLAttribute(this.parser.parseInline(token.tokens, this.parser.textRenderer));
        const base = sectionKey(text);
        let key = base;
        for (let suffix = 1; headings.has(key); suffix++) key = `${base}-${suffix}`;
        headings.add(key);
        return `<h${token.depth} data-section-key="${escapeHtml(key)}">${label}</h${token.depth}>\n`;
      },
      listitem(token) {
        const cls = token.task ? (token.checked ? ' class="md-task-item md-task-checked"' : ' class="md-task-item"') : "";
        return `<li${cls}>${this.parser.parse(token.tokens)}</li>\n`;
      },
      html(token) { return escapeHtml(token.text); },
      code(token) {
        const body = token.escaped ? token.text : escapeHtml(token.text);
        return codeCard(/^\S*/.exec(token.lang ?? "")?.[0], body.replace(/\n$/, "") + "\n") + "\n";
      },
      link(token) {
        const label = this.parser.parseInline(token.tokens);
        const destination = markdownTokenDestination(token.href);
        if (destination.kind === "rejected") return label;
        const title = token.title ? ` title="${escapeHtml(decodeHTMLAttribute(token.title))}"` : "";
        return `<a href="${escapeHtml(destination.href)}"${title}>${label}</a>`;
      },
      image(token) {
        const destination = markdownTokenDestination(token.href, true);
        const src = destination.kind === "external" ? destination.href
          : destination.kind === "local" ? resolveImage?.(destination.href) : null;
        const alt = decodeHTMLAttribute(this.parser.parseInline(token.tokens, this.parser.textRenderer));
        if (!src) return escapeHtml(alt);
        if (!remoteImages && destination.kind === "external") return `<a href="${escapeHtml(src)}">${escapeHtml(alt || src)}</a>`;
        const title = token.title ? ` title="${escapeHtml(decodeHTMLAttribute(token.title))}"` : "";
        return `<img src="${escapeHtml(src)}" alt="${escapeHtml(alt)}"${title}>`;
      },
    },
  });
}
