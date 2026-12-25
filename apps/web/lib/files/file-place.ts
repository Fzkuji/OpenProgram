/** A place inside a file, as the end of a link to it: `#L12`, `#page=12`, `#slide=3`, `#sheet=Costs&row=5`,
 *  `#chapter=2`, `#cell=4`. The search tool writes these links
 *  (openprogram/programs/tools/knowledge/collections/search_knowledge.py), and the file viewer goes there. */

type Text = (en: string, zh: string) => string;

export interface Place {
  page?: number; slide?: number; chapter?: number; cell?: number;
  sheet?: string; row?: number; end_row?: number; line?: number; end_line?: number;
}

const FRAGMENT = /#(L\d+(?:-L?\d+)?|(?:page|slide|chapter|cell)=\d+|sheet=.+&row=\d+)$/;

/** The path without such an end. */
export const withoutPlace = (path: string): string => path.replace(FRAGMENT, "");

/** The end itself, without `#` and still percent-encoded, or undefined. */
export const placeEnd = (path: string): string | undefined => FRAGMENT.exec(path.trim())?.[1];

/** What an end names, or null when it is no place (a heading of a Markdown file). */
export function parsePlace(fragment: string): Place | null {
  const line = /^#?L(\d+)/.exec(fragment);
  if (line) return { line: Number(line[1]) };
  const number = /^#?(page|slide|chapter|cell)=(\d+)$/.exec(fragment);
  if (number) return { [number[1]!]: Number(number[2]) };
  const sheet = /^#?sheet=(.+)&row=(\d+)$/.exec(fragment);
  if (!sheet) return null;
  try { return { sheet: decodeURIComponent(sheet[1]!), row: Number(sheet[2]) }; } catch { return null; }
}

/** The end a place is linked with; undefined where the document has no places. */
export function placeFragment(place: Place): string | undefined {
  if (place.line) return `L${place.line}`;
  if (place.sheet) return `sheet=${encodeURIComponent(place.sheet)}&row=${place.row ?? 1}`;
  for (const kind of ["page", "slide", "chapter", "cell"] as const) if (place[kind]) return `${kind}=${place[kind]}`;
  return undefined;
}

/** "page 12", "sheet Costs, rows 5–20"; "" where a document has no places. */
export function placeText(place: Place, text: Text): string {
  const span = (from: number, to: number | undefined) => (to && to > from ? `${from}–${to}` : String(from));
  const parts = [
    place.page && text(`page ${place.page}`, `第 ${place.page} 页`),
    place.slide && text(`slide ${place.slide}`, `第 ${place.slide} 张幻灯片`),
    place.sheet && text(`sheet ${place.sheet}`, `工作表 ${place.sheet}`),
    place.chapter && text(`chapter ${place.chapter}`, `第 ${place.chapter} 章`),
    place.cell && text(`cell ${place.cell}`, `第 ${place.cell} 个单元格`),
    place.row && text(`${place.end_row && place.end_row > place.row ? "rows" : "row"} ${span(place.row, place.end_row)}`, `第 ${span(place.row, place.end_row)} 行`),
    place.line && text(`${place.end_line && place.end_line > place.line ? "lines" : "line"} ${span(place.line, place.end_line)}`, `第 ${span(place.line, place.end_line)} 行`),
  ];
  return parts.filter(Boolean).join(text(", ", "，"));
}
