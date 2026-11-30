import type { MarkedExtension, Tokens } from "marked";

/**
 * The directives the Codex app's agent writes into its replies, which the
 * Codex app draws and stock markdown would show as literal text:
 *   - `:codex-file-citation{path="…" purpose="source"}` cites a file: a
 *     link to it named by its file name;
 *   - `::code-comment{title="…" body="…" file="…" start=10 end=11}` is a
 *     comment on code lines: its title in bold, its body, and a link to
 *     the lines;
 *   - `::browser-complete{title="…"}`, `::created-thread{…}` and any other
 *     line made of one `::name{…}` directive: its title, if it has one,
 *     as a line of text, and nothing otherwise.
 * Attributes are `key="value"` (with `\"` inside) or `key=value`.
 */
const ATTR = /([A-Za-z_][\w-]*)=(?:"((?:\\.|[^"\\])*)"|([^\s}]+))/g;
const CITATION = /^:codex-file-citation\{([^}\n]*)\}/;
const LEAF = /^ {0,3}::([a-z]+(?:-[a-z]+)+)\{((?:\\.|"(?:\\.|[^"\\])*"|[^}\n])*)\}[ \t]*(?:\n+|$)/;

function attributes(src: string): Record<string, string> {
  const found: Record<string, string> = {};
  for (const m of src.matchAll(ATTR)) {
    found[m[1]] = m[2] !== undefined ? m[2].replace(/\\(.)/g, "$1") : m[3];
  }
  return found;
}

function fileName(path: string): string {
  return path.split(/[\\/]/).filter(Boolean).pop() || path;
}

/** The markdown a directive stands for, read again by the stock rules. */
function shown(name: string, attrs: Record<string, string>): string {
  if (name === "code-comment") {
    const lines = attrs.start ? `:${attrs.start}${attrs.end && attrs.end !== attrs.start ? `-${attrs.end}` : ""}` : "";
    const file = attrs.file ? ` ${fileLink(attrs.file, `${fileName(attrs.file)}${lines}`)}` : "";
    return [attrs.title && `**${escaped(attrs.title)}**`, attrs.body && escaped(attrs.body)]
      .filter(Boolean).join(" ") + file;
  }
  return attrs.title ? escaped(attrs.title) : "";
}

function escaped(text: string): string {
  return text.replace(/([\\`*_[\]<>#|~])/g, "\\$1");
}

function fileLink(path: string, text: string): string {
  return `[${escaped(text)}](<${path.replace(/[<>]/g, encodeURIComponent)}>)`;
}

export const codexDirectives: MarkedExtension = {
  extensions: [
    {
      name: "codexFileCitation",
      level: "inline",
      start(src) {
        const i = src.indexOf(":codex-file-citation{");
        return i < 0 ? undefined : i;
      },
      tokenizer(src) {
        const m = CITATION.exec(src);
        if (!m) return undefined;
        const path = attributes(m[1]).path;
        if (!path) return { type: "text", raw: m[0], text: "" } as Tokens.Text;
        return {
          type: "link",
          raw: m[0],
          href: encodeURI(path),
          title: null,
          text: fileName(path),
          tokens: [{ type: "text", raw: fileName(path), text: fileName(path) }],
        } as Tokens.Link;
      },
    },
    {
      name: "codexLeafDirective",
      level: "block",
      // Where a paragraph may stop: only at a line's start (marked asks from the
      // paragraph's second character on, so the start of ``src`` is mid-line).
      start(src) {
        const m = /\n {0,3}::[a-z]+(?:-[a-z]+)+\{/.exec(src);
        return m ? m.index + 1 : undefined;
      },
      tokenizer(src) {
        const m = LEAF.exec(src);
        if (!m) return undefined;
        // A token of its own, not a paragraph, which marked would join the next
        // paragraph's lines onto.
        const text = shown(m[1], attributes(m[2]));
        const token = { type: "codexLeafDirective", raw: m[0], text, tokens: [] as Tokens.Generic[] };
        this.lexer.inline(text, token.tokens);
        return token;
      },
      renderer(token) {
        return token.text ? `<p>${this.parser.parseInline(token.tokens ?? [])}</p>\n` : "";
      },
    },
  ],
};
