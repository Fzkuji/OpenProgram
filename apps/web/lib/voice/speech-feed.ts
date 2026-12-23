/**
 * Hands over an answer's words while the answer is still being written: each
 * sentence once, when it is complete, and nothing of a code block or a
 * formula that has not ended yet. Pure, so tests load it as it is.
 */
import { speakableText } from "./speakable-text.ts";

export class SpeechFeed {
  /** How much of the Markdown was handed over or skipped. */
  private at = 0;

  /** The words that became complete since the last call. `closed`: the text
   *  does not grow any more, so its last sentence is complete as it is. */
  take(markdown: string, closed: boolean): string {
    const rest = markdown.slice(this.at);
    const length = closed ? rest.length : finishedLength(rest);
    this.at += length;
    return length ? speakableText(rest.slice(0, length)) : "";
  }
}

const FENCE = /^[ \t]*(```|~~~|\$\$)/;

/** How much of `text`, which may still grow, reads the same when it does. */
function finishedLength(text: string): number {
  let done = 0;
  let from = 0;
  let fence = "";
  for (const line of text.match(/[^\n]*\n|[^\n]+$/g) ?? []) {
    const to = from + line.length;
    const whole = line.endsWith("\n");
    const mark = FENCE.exec(line)?.[1] ?? "";
    if (fence) {
      if (fence === "$$" ? line.includes(fence) : mark === fence) {
        fence = "";
        if (whole) done = to;
      }
    } else if (mark && !(mark === "$$" && line.trimStart().indexOf(mark, 2) > 0)) {
      fence = mark;
    } else if (whole) {
      done = to;
    } else if (!line.trimStart().startsWith("|")) {
      done = from + sentencesLength(line);
    }
    from = to;
  }
  return done;
}

const SENTENCE_END = /[。！？；…]+["”’」』）)]*|[.!?;]+["”’)*_]*(?=\s)/g;

/** The length of the complete sentences at the start of an unfinished line. */
function sentencesLength(line: string): number {
  let length = 0;
  for (const end of line.matchAll(SENTENCE_END)) {
    const to = (end.index ?? 0) + end[0].length;
    const before = line.slice(0, to);
    if (balanced(before) && !/^\s*(?:\d+[.)]|[-*+])$/.test(before)) length = to;
  }
  return length;
}

/** Whether no emphasis, code or link is left open. */
function balanced(text: string): boolean {
  const count = (mark: string) => text.split(mark).length - 1;
  return count("**") % 2 === 0 && count("`") % 2 === 0
    && count("[") <= count("]") && !/\]\([^)\s]*$/.test(text);
}
