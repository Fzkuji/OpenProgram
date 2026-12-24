/**
 * Finds what says who somebody is in a line of text: e-mail addresses, the
 * folder name after `Users` or `home` in a path, and the given names (the
 * person's own, their computers', their accounts'). Pure and without imports:
 * the page covers what it finds (personal-cover.ts) and the terminal
 * interface too (apps/cli/src/utils/interfaceView.ts).
 */

export type PersonalRanges = [start: number, end: number][];
export type PersonalMatcher = (text: string) => PersonalRanges;

/** An address may already be shortened with `*` or `…`, as in `f***@gmail.com`. */
const EMAIL = "[\\p{L}\\p{N}_.%+*…-]{1,64}@[\\p{L}\\p{N}*…-]{1,63}(?:\\.[\\p{L}\\p{N}*…-]{1,63})*\\.\\p{L}{2,}";
/** On Windows a path is also written in lower case; elsewhere `users` is a word of web addresses. */
const FOLDERS = "(?:[\\\\/]+(?:Users|home)|(?<=\\b[A-Za-z]:)[\\\\/]+users)";
/** With a separator after it the folder name may hold spaces; at the end of a path it stops at one. */
const HOME = FOLDERS + "[\\\\/]+(?:([^\\\\/\"'<>|:*?\\r\\n]{1,64})(?=[\\\\/])|([^\\\\/\\s\"'`<>|:*?,;()\\[\\]]+))";
/** Letters of scripts written without spaces: no word edge is asked for beside them. */
const UNSPACED = /[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Hangul}]/u;
const WORD = /[\p{L}\p{N}]/u;
/** Folders beside the ones of people. */
const SHARED_FOLDERS = new Set(["public", "shared", "default", "all users"]);

const escaped = (name: string) => name.replace(/[.*+?^${}()|[\]\\/]/g, "\\$&");

/** Whether the characters on both sides of a border belong to one word. */
function joined(left: string | undefined, right: string | undefined): boolean {
  return !!left && !!right && WORD.test(left) && WORD.test(right) && !UNSPACED.test(left) && !UNSPACED.test(right);
}

/** The character that ends at `index`, a surrogate pair as one. */
function before(text: string, index: number): string | undefined {
  const low = text.charCodeAt(index - 1);
  return index > 1 && low >= 0xdc00 && low <= 0xdfff ? text.slice(index - 2, index) : text[index - 1];
}

function after(text: string, index: number): string | undefined {
  const point = text.codePointAt(index);
  return point === undefined ? undefined : String.fromCodePoint(point);
}

/** A computer's or a system user's name is one word and is also written in another case. */
function spellings(name: string): string[] {
  return /[\d-]/.test(name) && !/\s/.test(name) ? [name, name.toLowerCase(), name.toUpperCase()] : [name];
}

export function personalMatcher(names: readonly string[]): PersonalMatcher {
  const wanted = [...new Set(names.map((name) => name.trim()).filter((name) => name.length > 1).flatMap(spellings))]
    .sort((a, b) => b.length - a.length);
  const nameParts = wanted.length ? `|(${wanted.map(escaped).join("|")})` : "";
  const pattern = new RegExp(`(${EMAIL})|${HOME}${nameParts}`, "gu");
  const maybe = new RegExp(`@|[\\\\/](?:[Uu]sers|home)[\\\\/]${wanted.length ? `|${wanted.map(escaped).join("|")}` : ""}`, "u");
  return (text) => {
    if (text.length < 2 || !maybe.test(text)) return [];
    const found: PersonalRanges = [];
    pattern.lastIndex = 0;
    for (let match = pattern.exec(text); match; match = pattern.exec(text)) {
      const [whole, email, inPath, atEnd, name] = match;
      const folder = inPath ?? atEnd;
      const part = email ?? folder ?? name ?? whole;
      const end = match.index + whole.length;
      const start = end - part.length;
      if (folder !== undefined && SHARED_FOLDERS.has(folder.toLowerCase())) continue;
      if (name !== undefined && (joined(before(text, start), after(text, start)) || joined(before(text, end), after(text, end)))) {
        // Part of a longer word: go on behind its first character.
        pattern.lastIndex = start + 1;
        continue;
      }
      found.push([start, end]);
    }
    return found;
  };
}
