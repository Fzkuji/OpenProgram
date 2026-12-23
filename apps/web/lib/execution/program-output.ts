/**
 * What a program printed, as the page holds it.
 *
 * The Worker answers with the output after a place this page names
 * (`GET /api/process/{id}?from=`, host/processes/output.py): settled text,
 * which is only ever added to, and the unfinished line, which a progress bar
 * draws again and each answer therefore replaces. The settled text is held
 * in blocks, so that an answer changes the last of them only, and its middle
 * is dropped at the size the Worker keeps.
 */

/** Settled text from byte `at` to byte `end` of the output. */
type OutputSegment = { at: number; end: number; text: string };

export type OutputAnswer = {
  /** The place asked for, or 0 when this output does not have it. */
  from: number; next: number; end: number; open: string; segments: OutputSegment[];
};

/** `offset`: how many characters of settled text came before the block, the dropped ones included. */
export type OutputBlock = OutputSegment & { offset: number };

export type ProgramOutputText = {
  /** Changes when the text was read from its beginning again. */
  reading: number;
  blocks: readonly OutputBlock[];
  /** The place to ask from; behind the last block where output is missing. */
  next: number;
  open: string;
  /** Characters of settled text so far, the dropped ones included. */
  length: number;
};

const HEAD_BYTES = 1024 * 1024;
const TAIL_BYTES = 1024 * 1024;
/** A block of this size takes no more text once it ends a line, one of
 *  LONGEST_BLOCK none in any case: a line can be longer than all that is kept. */
export const BLOCK_SIZE = 64 * 1024;
const LONGEST_BLOCK = 4 * BLOCK_SIZE;

let readings = 0;
const bytes = new TextEncoder();

const isFull = (text: string) => text.length >= LONGEST_BLOCK || (text.length >= BLOCK_SIZE && text.endsWith("\n"));

/** Where the first block of a longer text ends: after a line, never inside a character. */
function blockEnd(text: string): number {
  if (text.length <= BLOCK_SIZE) return text.length;
  const line = text.indexOf("\n", BLOCK_SIZE - 1);
  if (line >= 0 && line < LONGEST_BLOCK) return line + 1;
  if (text.length <= LONGEST_BLOCK) return text.length;
  const unit = text.charCodeAt(LONGEST_BLOCK - 1);
  return unit >= 0xd800 && unit < 0xdc00 ? LONGEST_BLOCK - 1 : LONGEST_BLOCK;
}

/** The held output with an answer added to it. */
export function mergeOutput(held: ProgramOutputText | null, answer: OutputAnswer): ProgramOutputText {
  const base = held && answer.from === held.next ? held
    : { reading: ++readings, blocks: [], next: 0, open: "", length: 0 } satisfies ProgramOutputText;
  if (base === held && !answer.segments.length && answer.open === held.open && answer.next === held.next) return held;
  const blocks = [...base.blocks];
  let length = base.length;
  for (const segment of answer.segments) {
    let { at, text } = segment;
    const last = blocks.at(-1);
    if (last && last.end === at && !isFull(last.text)) {
      blocks.pop();
      length = last.offset;
      at = last.at;
      text = last.text + text;
    }
    while (text) {
      const cut = blockEnd(text);
      const part = text.slice(0, cut);
      const end = cut === text.length ? segment.end : Math.min(segment.end, at + bytes.encode(part).length);
      blocks.push({ at, end, text: part, offset: length });
      length += cut;
      at = end;
      text = text.slice(cut);
    }
  }
  const tail = answer.end - TAIL_BYTES;
  return { reading: base.reading, next: answer.next, open: answer.open, length,
    blocks: tail > HEAD_BYTES ? blocks.filter(block => block.at < HEAD_BYTES || block.end > tail) : blocks };
}

/** The same words as host/processes/output.py `omitted`. */
export const omittedWords = (missing: number) => (missing > 0 ? `\n... ${missing} bytes omitted ...\n` : "");

/** How many bytes are missing before block `index`; for the index after the last one, before the open line. */
export const missingBefore = (output: ProgramOutputText, index: number): number =>
  (output.blocks[index]?.at ?? output.next) - (output.blocks[index - 1]?.end ?? 0);

export const isEmptyOutput = (output: ProgramOutputText) => output.next === 0 && !output.open;

// ---- a terminal view ---------------------------------------------------------

/** What a terminal view was given of an output. */
export type ShownOutput = Pick<ProgramOutputText, "reading" | "length" | "open">;

const SAVE_CURSOR = "\x1b7";
/** To where the unfinished line began, with the colours it began with, and erase from there. */
const ERASE_OPEN = "\x1b8\x1b[J";

/** What to write into a terminal that shows `shown` so that it shows
 *  `output`; null when only a cleared terminal can. `cells` is the size of its screen:
 *  the start of a line that fills it may have scrolled out of reach. */
export function terminalUpdate(shown: ShownOutput, output: ProgramOutputText, cells: number): string | null {
  if (shown.reading !== output.reading) return null;
  let settled = "";
  output.blocks.forEach((block, index) => {
    if (block.offset + block.text.length <= shown.length) return;
    // Text the page dropped itself was shown before; only a place never shown is marked.
    if (block.offset >= shown.length) settled += omittedWords(missingBefore(output, index));
    settled += block.text.slice(Math.max(0, shown.length - block.offset));
  });
  if (settled.startsWith(shown.open) && settled) {
    return settled.slice(shown.open.length) + SAVE_CURSOR + output.open;
  }
  if (!settled && output.open.startsWith(shown.open)) return output.open.slice(shown.open.length);
  if (shown.open.length >= cells / 2) return null;
  return ERASE_OPEN + settled + SAVE_CURSOR + output.open;
}

/** All of the output, for a cleared terminal. */
export const terminalText = (output: ProgramOutputText): string =>
  output.blocks.map((block, index) => omittedWords(missingBefore(output, index)) + block.text).join("")
  + omittedWords(missingBefore(output, output.blocks.length)) + SAVE_CURSOR + output.open;
