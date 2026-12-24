/** What differs between two states of an Office document's content, for the marks of the viewer. */
import type { OfficeBlock, OfficePreviewPayload, OfficeSheet } from "./office-preview.ts";

/** What stood at a place before; "" where nothing did. The keys are those of `blockKey` and `cellKey`. */
export interface DocumentChanges {
  before: Map<string, string>;
  /** Texts that are gone, by the key of the block they stood in front of; `end:` and the list's name after the last. */
  removed: Map<string, string[]>;
  /** Places that say the same and look different: other formats, or another picture. */
  looks: Set<string>;
  /** How many paragraphs, table cells or cells of a sheet differ, with the ones that are gone. */
  count: number;
}

/** `list` is "blocks", "notes" or `slide3`. */
export const blockKey = (list: string, index: number, row?: number, column?: number) => row === undefined ? `${list}#${index}` : `${list}#${index}:${row}:${column}`;
export const cellKey = (sheet: string, row: number, column: number) => `${sheet}!${row}:${column}`;

/** Above this many comparisons the middle part is taken as changed line by line. */
const MOST = 4_000_000;

/** For each entry of `after` the one of `before` it is, or -1; the longest common order of both. */
export function align(before: string[], after: string[]): number[] {
  const pairs = new Array<number>(after.length).fill(-1);
  let start = 0;
  while (start < before.length && start < after.length && before[start] === after[start]) pairs[start] = start++;
  let [a, b] = [before.length, after.length];
  while (a > start && b > start && before[a - 1] === after[b - 1]) pairs[--b] = --a;
  const [high, wide] = [a - start, b - start];
  if (!high || !wide || high * wide > MOST) return pairs;
  const table = new Uint16Array((high + 1) * (wide + 1));
  const at = (row: number, column: number) => row * (wide + 1) + column;
  for (let row = high - 1; row >= 0; row--) for (let column = wide - 1; column >= 0; column--) {
    table[at(row, column)] = before[start + row] === after[start + column] ? table[at(row + 1, column + 1)]! + 1
      : Math.max(table[at(row + 1, column)]!, table[at(row, column + 1)]!);
  }
  for (let row = 0, column = 0; row < high && column < wide;) {
    if (before[start + row] === after[start + column]) pairs[start + column++] = start + row++;
    else if (table[at(row + 1, column)]! >= table[at(row, column + 1)]!) row++;
    else column++;
  }
  return pairs;
}

/** The entries of `after` that are not in `before`, each with the one it stands in the place of (-1: it is new), and the entries that are gone, by the index they stood in front of. An entry takes the place of one of its own kind only. */
function differences(before: string[], after: string[], kinds?: { before: string[]; after: string[] }): { changed: [index: number, was: number][]; removed: Map<number, number[]>; same: [index: number, was: number][] } {
  const pairs = align(before, after);
  const same = pairs.flatMap((was, index): [number, number][] => was < 0 ? [] : [[index, was]]);
  const changed: [number, number][] = [];
  const removed = new Map<number, number[]>();
  const gone = (index: number, from: number, to: number) => {
    if (from < to) removed.set(index, [...removed.get(index) ?? [], ...Array.from({ length: to - from }, (_, step) => from + step)]);
  };
  let was = 0;
  for (let index = 0; index <= after.length; index++) {
    let end = index;
    while (end < after.length && pairs[end] === -1) end++;
    const next = end < after.length ? pairs[end]! : before.length;
    for (; index < end; index++) {
      let alike = was;
      while (alike < next && kinds && kinds.before[alike] !== kinds.after[index]) alike++;
      if (alike >= next) { changed.push([index, -1]); continue; }
      gone(index, was, alike);
      changed.push([index, alike]);
      was = alike + 1;
    }
    gone(end, was, next);
    was = next + 1;
  }
  return { changed, removed, same };
}

/** Whether two places that say the same have another look. Without the looks of both states it is not known. */
type Restyled = (before: string | undefined, after: string | undefined) => boolean;

function restyled(before: Record<string, string> | undefined, after: Record<string, string> | undefined): Restyled {
  // `p3-p5` stands for each of its paragraphs.
  const look = (looks: Record<string, string>, place: string) => {
    const range = /^(.*?p)(\d+)-p(\d+)$/.exec(place);
    if (!range) return looks[place];
    return Array.from({ length: Math.min(Number(range[3]) - Number(range[2]) + 1, 1000) }, (_, step) => looks[`${range[1]}${Number(range[2]) + step}`]).join();
  };
  return (was, now) => {
    if (!before || !after || !was || !now) return false;
    const [old, own] = [look(before, was), look(after, now)];
    return old !== undefined && own !== undefined && old !== own;
  };
}

const said = (block: OfficeBlock): string => block.type === "table" ? block.rows.map((row) => row.join("\t")).join("\n")
  : block.type === "chart" ? [block.chart.title, ...block.chart.rows.map((row) => row.join("\t"))].join("\n") : block.text;

function compareBlocks(list: string, before: OfficeBlock[], after: OfficeBlock[], out: DocumentChanges, other: Restyled): void {
  const texts = (blocks: OfficeBlock[]) => blocks.map((block) => `${block.type}\n${said(block)}`);
  const kinds = (blocks: OfficeBlock[]) => blocks.map((block) => block.type === "heading" ? "paragraph" : block.type);
  const { changed, removed, same } = differences(texts(before), texts(after), { before: kinds(before), after: kinds(after) });
  for (const [index, was] of same) {
    const [now, old] = [after[index]!, before[was]!];
    if (now.type === "table" && old.type === "table") {
      for (const [row, cells] of now.rows.entries()) for (const column of cells.keys()) {
        if (other(old.places?.[row]?.[column], now.places?.[row]?.[column])) out.looks.add(blockKey(list, index, row, column));
      }
    } else if (now.type !== "chart" && now.type !== "table" && old.type !== "chart" && old.type !== "table" && other(old.place, now.place)) out.looks.add(blockKey(list, index));
  }
  for (const [index, was] of changed) {
    const [now, old] = [after[index]!, was < 0 ? undefined : before[was]!];
    if (now.type === "table" && old?.type === "table" && now.rows.length === old.rows.length) {
      for (const [row, cells] of now.rows.entries()) for (const [column, cell] of cells.entries()) {
        if (cell !== (old.rows[row]?.[column] ?? "")) add(out, blockKey(list, index, row, column), old.rows[row]?.[column] ?? "");
        else if (other(old.places?.[row]?.[column], now.places?.[row]?.[column])) out.looks.add(blockKey(list, index, row, column));
      }
      continue;
    }
    add(out, blockKey(list, index), old ? said(old) : "");
  }
  for (const [index, gone] of removed) {
    const words = gone.map((at) => said(before[at]!)).filter((text) => text.trim());
    if (words.length) { out.removed.set(index < after.length ? blockKey(list, index) : `end:${list}`, words); out.count += words.length; }
  }
}

function add(out: DocumentChanges, key: string, before: string): void {
  out.before.set(key, before);
  out.count++;
}

const rowText = (sheet: OfficeSheet) => sheet.rows.map((row) => row.cells.map((cell) => cell ? `${cell.text}\u0001${cell.formula ?? ""}` : "").join("\u0002"));

function compareSheets(before: OfficeSheet, after: OfficeSheet, out: DocumentChanges, other: Restyled): void {
  // A row that moved because others were put in or taken out above it is the same row.
  const { changed, removed, same } = differences(rowText(before), rowText(after));
  const looked = (now: OfficeSheet["rows"][number], old: OfficeSheet["rows"][number], column: number) => {
    if (other(cellKey(before.name, old.row, column), cellKey(after.name, now.row, column))) out.looks.add(cellKey(after.name, now.row, column));
  };
  for (const [index, was] of same) for (const column of after.rows[index]!.cells.keys()) looked(after.rows[index]!, before.rows[was]!, column + 1);
  for (const [index, was] of changed) {
    const [now, old] = [after.rows[index]!, was < 0 ? undefined : before.rows[was]!];
    const width = Math.max(now.cells.length, old?.cells.length ?? 0);
    for (let column = 0; column < width; column++) {
      const [cell, held] = [now.cells[column], old?.cells[column]];
      if ((cell?.text ?? "") !== (held?.text ?? "") || (cell?.formula ?? "") !== (held?.formula ?? "")) {
        add(out, cellKey(after.name, now.row, column + 1), held ? held.formula ? `${held.text} (=${held.formula})`.trim() : held.text : "");
      } else if (old) looked(now, old, column + 1);
    }
  }
  for (const [index, gone] of removed) {
    out.removed.set(index < after.rows.length ? cellKey(after.name, after.rows[index]!.row, 0) : `end:${after.name}`,
      gone.map((at) => before.rows[at]!.cells.map((cell) => cell?.text ?? "").join("\t")));
    out.count += gone.length;
  }
}

/** What the document says now and did not say before. Two kinds of documents have nothing in common. */
export function documentChanges(before: OfficePreviewPayload, after: OfficePreviewPayload): DocumentChanges {
  const out: DocumentChanges = { before: new Map(), removed: new Map(), looks: new Set(), count: 0 };
  const other = restyled(before.looks, after.looks);
  if (before.kind === "docx" && after.kind === "docx") {
    compareBlocks("blocks", before.blocks, after.blocks, out, other);
    const notes = (data: typeof before): OfficeBlock[] => data.notes.map((text, index) => ({ type: "paragraph", text, place: data.note_places?.[index] }));
    compareBlocks("notes", notes(before), notes(after), out, other);
  } else if (before.kind === "xlsx" && after.kind === "xlsx") {
    for (const [index, sheet] of after.sheets.entries()) {
      const old = before.sheets.find((item) => item.name === sheet.name) ?? (before.sheets.length === after.sheets.length ? before.sheets[index] : undefined);
      compareSheets(old ?? { ...sheet, rows: [] }, sheet, out, other);
    }
  } else if (before.kind === "pptx" && after.kind === "pptx") {
    const whole = (slide: (typeof before.slides)[number]) => JSON.stringify([slide.title, slide.blocks.map(said), slide.notes]);
    const { changed, removed, same } = differences(before.slides.map(whole), after.slides.map(whole));
    for (const [index, was] of same) {
      const [now, old] = [after.slides[index]!, before.slides[was]!];
      if (other(old.title_place, now.title_place)) out.looks.add(`slide${now.index}#title`);
      if (other(old.notes_place, now.notes_place)) out.looks.add(`slide${now.index}#notes`);
      compareBlocks(`slide${now.index}`, old.blocks, now.blocks, out, other);
    }
    for (const [index, was] of changed) {
      const [now, old] = [after.slides[index]!, was < 0 ? undefined : before.slides[was]!];
      const list = `slide${now.index}`;
      if (now.title !== (old?.title ?? "")) add(out, `${list}#title`, old?.title ?? "");
      else if (other(old?.title_place, now.title_place)) out.looks.add(`${list}#title`);
      if (now.notes !== (old?.notes ?? "")) add(out, `${list}#notes`, old?.notes ?? "");
      else if (other(old?.notes_place, now.notes_place)) out.looks.add(`${list}#notes`);
      compareBlocks(list, old?.blocks ?? [], now.blocks, out, other);
    }
    for (const [index, gone] of removed) {
      out.removed.set(index < after.slides.length ? `slide${after.slides[index]!.index}` : "end:slides", gone.map((at) => before.slides[at]!.title || `#${before.slides[at]!.index}`));
      out.count += gone.length;
    }
  }
  return out;
}

/** The lines of a PDF page that the page did not have before. Both are the texts of the page in the order they are drawn. */
export function newLines(before: string[], after: string[]): Set<number> {
  return new Set(align(before, after).flatMap((was, index) => was === -1 && after[index]!.trim() ? [index] : []));
}
