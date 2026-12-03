import type { MarkedExtension } from "marked";

/**
 * Obsidian callouts (which GitHub alerts are a subset of): a quote that
 * opens with `> [!type]` becomes a tinted box titled by its kind, or by the
 * text after the marker. `[!type]-` folds it shut and `[!type]+` folds it
 * open. Aliases map to Obsidian's thirteen families, and an unknown kind is
 * drawn as a note. The title and body are parsed child tokens and the
 * family comes from a fixed set, so no source-authored HTML gets through.
 * The look is in app/styles/base/callouts.css.
 */
const ALIASES: Record<string, string> = {
  summary: "abstract", tldr: "abstract", hint: "tip", important: "tip",
  check: "success", done: "success", help: "question", faq: "question",
  caution: "warning", attention: "warning", fail: "failure", missing: "failure",
  error: "danger", cite: "quote",
};
/** A line that starts a block of its own, so it cannot continue a paragraph. */
const LAZY_STOP = /^ {0,3}(?:>|#{1,6}(?:[ \t]|$)|[-*+][ \t]|\d{1,9}[.)][ \t]|```|~~~|\||(?:[-*_][ \t]*){3,}$)/;
const FAMILIES = new Set(["note", "abstract", "info", "todo", "tip", "success", "question", "warning", "failure", "danger", "bug", "example", "quote"]);

export function calloutFamily(kind: string): string {
  return ALIASES[kind] ?? (FAMILIES.has(kind) ? kind : "note");
}

export const callouts: MarkedExtension = {
  extensions: [{
    name: "obsidianCallout",
    level: "block",
    start(source) {
      const index = source.search(/\n {0,3}>[ \t]*\[!/);
      return index < 0 ? undefined : index + 1;
    },
    tokenizer(source) {
      const match = /^ {0,3}>[ \t]*\[!([\w-]+)\]([+-]?)[ \t]*([^\n]*)(?:\n|$)((?: {0,3}>[^\n]*(?:\n|$))*)/.exec(source);
      if (!match) return;
      let raw = match[0];
      let body = match[4].replace(/^ {0,3}>[ \t]?/gm, "");
      // A quote's open paragraph takes the lines after it that start no
      // block of their own (CommonMark's lazy continuation).
      const last = body.split("\n").filter(line => line.trim()).pop();
      if (last && body.trimEnd() === body.replace(/\n$/, "") && !LAZY_STOP.test(last) && !/^(?: {4}|\t)/.test(last)) {
        for (const line of source.slice(raw.length).match(/[^\n]*(?:\n|$)/g) ?? []) {
          if (!line || !line.trim() || LAZY_STOP.test(line)) break;
          raw += line;
          body += line;
        }
      }
      const kind = match[1].toLowerCase();
      const title = match[3].trim() || kind.charAt(0).toUpperCase() + kind.slice(1);
      return {
        type: "obsidianCallout", raw, kind, fold: match[2],
        titleTokens: this.lexer.inlineTokens(title), tokens: this.lexer.blockTokens(body, []),
      };
    },
    renderer(token) {
      const title = this.parser.parseInline(token.titleTokens);
      const body = token.tokens?.length ? `<div class="callout-content">${this.parser.parse(token.tokens)}</div>` : "";
      const attrs = `class="callout" data-callout="${calloutFamily(token.kind)}"`;
      if (!token.fold) return `<div ${attrs}><div class="callout-title">${title}</div>${body}</div>\n`;
      return `<details ${attrs}${token.fold === "+" ? " open" : ""}><summary class="callout-title">${title}</summary>${body}</details>\n`;
    },
  }],
};
