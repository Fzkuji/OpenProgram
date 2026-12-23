import { Tokenizer, type MarkedExtension } from "marked";

/**
 * `[name](/Users/me/My Files/deck.pptx)`: a link to a local file whose path
 * has a space in it.
 *
 * CommonMark ends a link destination at the first space unless it is
 * wrapped in `<…>`, so the stock parser leaves the whole link as literal
 * text. Models write local paths exactly this way (folders like
 * "ICDM 2026"), and nothing else can be meant by a destination that starts
 * like a path, so this inline extension accepts it when the destination is
 * a root, home, `file://` or drive path and the default rules would refuse
 * it. One level of parentheses inside the path ("deck (1).pptx") is kept.
 *
 * A drive path with a backslash or a space is taken here too, as a link or
 * an image and also in `<…>`: the stock rules read `\.` and `\_` as escapes, so
 * `C:\Users\me\.config\a.md` would lose its separators. Its text may hold one
 * level of brackets, so an image can be the link (`[![chart](…)](…)`), and
 * a definition (`[1]: C:\Users\me\.config\a.md`) keeps its path the same way.
 * The href is percent-encoded; links resolve it back to the path
 * (lib/files/prose-file-paths.ts).
 *
 * In the link text a backslash is only ever half of an escape, or the last
 * character before `]` (`[C:\out\](…)`): one way to read it keeps the match
 * linear in the text's length.
 */
const LINK = /^\[((?:\\.|[^\[\]\\\n])+\\?)\]\(\s*((?:file:\/\/|\/(?!\/)|~\/|[A-Za-z]:[\\/])(?:[^()\n]|\([^()\n]*\))*?)\s*\)/;

const DRIVE_LINK = /^(!?)\[((?:\\.|[^\[\]\\\n]|\[(?:\\.|[^\[\]\\\n])*\])*\\?)\]\(\s*(?:<([A-Za-z]:[\\/][^<>\n]*)>|([A-Za-z]:[\\/](?:[^()\n<>"]|\([^()\n<>"]*\))*?))\s*\)/;

export const spacedPathLinks: MarkedExtension = {
  tokenizer: {
    def(src) {
      const token = Tokenizer.prototype.def.call(this, src);
      const path = this.rules.block.def.exec(src)?.[2]?.replace(/^<(.*)>$/, "$1");
      if (!token || !path || !/^[A-Za-z]:[\\/]/.test(path) || !path.includes("\\")) return false;
      return { ...token, href: encodeURI(path) };
    },
  },
  extensions: [
    {
      name: "spacedPathLink",
      level: "inline",
      start(src) {
        const i = src.search(/!?\[/);
        return i < 0 ? undefined : i;
      },
      tokenizer(src) {
        const drive = DRIVE_LINK.exec(src);
        const path = drive?.[3] ?? drive?.[4];
        if (drive && path && /[\\\s]/.test(path)) {
          return {
            type: drive[1] ? "image" : "link",
            raw: drive[0],
            href: encodeURI(path),
            title: null,
            text: drive[2],
            tokens: this.lexer.inlineTokens(drive[2]),
          };
        }
        const m = LINK.exec(src);
        if (!m || !/\s/.test(m[2])) return undefined;
        return {
          type: "link",
          raw: m[0],
          href: encodeURI(m[2]),
          title: null,
          text: m[1],
          tokens: this.lexer.inlineTokens(m[1]),
        };
      },
    },
  ],
};
