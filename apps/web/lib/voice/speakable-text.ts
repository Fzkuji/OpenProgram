/**
 * An answer's Markdown as the words to say: no code blocks, no marks, no
 * addresses. Pure, so tests load it as it is.
 */

export function speakableText(markdown: string): string {
  return markdown
    .replace(/\r\n?/g, "\n")
    // Fenced code, closed or still open, and HTML comments.
    .replace(/^[ \t]*(```|~~~)[^\n]*\n[\s\S]*?(?:^[ \t]*\1[^\n]*$|$(?![\s\S]))/gm, "\n")
    .replace(/<!--[\s\S]*?-->/g, "")
    .replace(/\$\$[\s\S]*?\$\$/g, "\n")
    // Images go, links keep their words, bare addresses go.
    .replace(/!\[[^\]]*\]\([^)]*\)/g, "")
    .replace(/\[([^\]]+)\]\([^)]*\)/g, "$1")
    .replace(/<?\bhttps?:\/\/[^\s<>()，。；）]+>?/g, "")
    .replace(/<\/?[a-zA-Z][^>\n]*>/g, "")
    // A table: its rule goes, its cells are read with pauses.
    .replace(/^[ \t]*\|?[ \t]*:?-+:?[ \t]*(\|[ \t]*:?-+:?[ \t]*)*\|?[ \t]*$/gm, "")
    .replace(/^[ \t]*\|(.*)\|[ \t]*$/gm, (_row, cells: string) => cells.split("|").map((cell) => cell.trim()).filter(Boolean).join(", "))
    .replace(/^[ \t]*([-*_])([ \t]*\1){2,}[ \t]*$/gm, "")
    .replace(/^[ \t]{0,3}#{1,6}[ \t]+/gm, "")
    .replace(/^[ \t]*(?:>[ \t]?)+/gm, "")
    .replace(/^[ \t]*[-*+][ \t]+(?:\[[ xX]\][ \t]+)?/gm, "")
    .replace(/`([^`\n]+)`/g, "$1")
    .replace(/(\*\*\*|\*\*|~~|__)(?=\S)([\s\S]*?\S)\1/g, "$2")
    .replace(/(^|[^\w*])\*(?=\S)([^*\n]*?\S)\*(?!\w)/g, "$1$2")
    .replace(/[ \t]+/g, " ")
    .replace(/ *\n */g, "\n")
    .replace(/\n{2,}/g, "\n")
    .trim();
}

/** `text` in pieces of at most `limit` characters, cut after a sentence when
 *  one ends, else after a clause or a word. */
export function splitForSpeech(text: string, limit: number): string[] {
  const pieces: string[] = [];
  let rest = text.trim();
  while (rest.length > limit) {
    const head = rest.slice(0, limit);
    const at = [/[\s\S]*(?:[。！？；!?\n]|[.;](?=\s))/, /[\s\S]*(?:[，、：]|[,:](?=\s))/, /[\s\S]*\s/]
      .map((ending) => ending.exec(head)?.[0].length ?? 0)
      .find((length) => length >= limit / 4) ?? wholeLength(head);
    const piece = rest.slice(0, at).trim();
    if (piece) pieces.push(piece);
    rest = rest.slice(at).trim();
  }
  if (rest) pieces.push(rest);
  return pieces;
}

/** Not between the two halves of one character. */
function wholeLength(head: string): number {
  const last = head.charCodeAt(head.length - 1);
  return last >= 0xd800 && last <= 0xdbff ? head.length - 1 : head.length;
}

/** The language a system voice is chosen by. */
export function speechLanguage(text: string, preferred: string): string {
  if (/[\u3040-\u30ff]/.test(text)) return "ja-JP";
  if (/[\uac00-\ud7af]/.test(text)) return "ko-KR";
  if (/[\u4e00-\u9fff]/.test(text)) return /^zh\b/i.test(preferred) && preferred.includes("-") ? preferred : "zh-CN";
  return /^(zh|ja|ko)\b/i.test(preferred) || !preferred ? "en-US" : preferred;
}
