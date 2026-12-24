/** The content of an Office file as `/api/documents/office-preview` gives it, and a sheet laid out as a table. */

export type OfficeBlock =
  /** `place` says where in the file it stands, as the office-files skill writes it (document-places.ts). */
  | { type: "heading"; level?: number; text: string; place?: string }
  | { type: "paragraph"; text: string; indent?: number; label?: string; place?: string }
  | { type: "table"; rows: string[][]; places?: string[][] }
  | { type: "chart"; chart: OfficeChart };

/** The values of a chart: each row is a point's label, then its value in every series. */
export interface OfficeChart { title: string; series: string[]; rows: string[][] }

export interface OfficeCell { text: string; formula?: string }

export interface OfficeSheet {
  name: string;
  hidden: boolean;
  /** Only rows with a value; `row` counts from 1 and `cells[0]` is column A. */
  rows: { row: number; cells: (OfficeCell | null)[] }[];
  truncated: boolean;
  merged: { row: number; column: number; rows: number; columns: number }[];
  comments: { cell: string; text: string }[];
  /** Charts, and as text what else lies on the sheet: text boxes and pictures. */
  charts: (string | OfficeChart)[];
}

/** `changeable`: the file is in a format whose places can be changed (.docx, .xlsx, .pptx). */
export type OfficePreviewPayload = {
  truncated: boolean; changeable?: boolean;
  /** A code of the look of each paragraph (`p12`) and cell (`Sheet 1!2:3`), when it was asked for. */
  looks?: Record<string, string>;
} & (
  | { kind: "docx"; blocks: OfficeBlock[]; notes: string[]; note_places?: string[] }
  | { kind: "xlsx"; sheets: OfficeSheet[] }
  | { kind: "pptx"; slides: { index: number; title: string; title_place?: string; hidden: boolean; notes: string; notes_place?: string; blocks: OfficeBlock[] }[] }
);

export interface GridCell { column: number; text: string; formula?: string; rows?: number; columns?: number }
export interface GridRow { number: number; cells: GridCell[]; /** This many empty rows stand here instead. */ gap?: number }

const TRACKED = "[the document has tracked changes; the text above reads as if all are accepted]";
const MARKS: Record<string, string> = {
  "text box": "文本框", image: "图片", diagram: "图示", chart: "图表", comment: "批注", "page header": "页眉", "page footer": "页脚",
};

/** The reader's own marks, such as `[image: Logo]`, in the language of the interface; the file's text stays as it is. */
export function localizedMarks(value: string, text: (en: string, zh: string) => string): string {
  if (value === TRACKED) return text(TRACKED, "[此文档含有修订；上面的文字按全部接受修订后显示]");
  return value.replace(/\[(text box|image|diagram|chart|comment|page header|page footer)(?=[\]:; ])/g, (_mark, kind: string) => `[${text(kind, MARKS[kind]!)}`);
}

/** Empty rows up to this many are drawn; more are counted in one row. */
const DRAWN_GAP = 5;

/** `A` for 1, `AA` for 27. */
export function columnName(column: number): string {
  let name = "";
  for (let rest = column; rest > 0; rest = Math.floor((rest - 1) / 26)) name = String.fromCharCode(65 + ((rest - 1) % 26)) + name;
  return name;
}

/** The rows of a sheet's table: empty rows in their place, and a merged range as one cell that spans the drawn rows. */
export function sheetGrid(sheet: OfficeSheet): { columns: number; rows: GridRow[] } {
  const columns = sheet.rows.reduce((most, row) => Math.max(most, row.cells.length), 0);
  const rows: GridRow[] = [];
  const held = new Map(sheet.rows.map((row) => [row.row, row.cells]));
  let before = 0;
  for (const { row } of sheet.rows) {
    if (row - before - 1 > DRAWN_GAP) rows.push({ number: before + 1, cells: [], gap: row - before - 1 });
    else for (let number = before + 1; number < row; number++) rows.push({ number, cells: [] });
    rows.push({ number: row, cells: [] });
    before = row;
  }
  const place = new Map(rows.map((row, index) => [row.number, index]));
  const covered = new Set<string>();
  const spans = new Map<string, { rows: number; columns: number }>();
  for (const range of sheet.merged) {
    const first = place.get(range.row);
    if (first === undefined || range.column > columns || rows[first]!.gap) continue;
    const wide = Math.min(range.columns, columns - range.column + 1);
    let high = 0;
    // A row that stands for many empty ones ends the span: nothing is drawn in it.
    while (high < range.rows && rows[first + high] && !rows[first + high]!.gap && rows[first + high]!.number === range.row + high) high++;
    spans.set(`${range.row}:${range.column}`, { rows: high, columns: wide });
    for (let down = 0; down < high; down++) for (let right = 0; right < wide; right++) {
      if (down || right) covered.add(`${range.row + down}:${range.column + right}`);
    }
  }
  for (const row of rows) {
    if (row.gap) continue;
    const cells = held.get(row.number) ?? [];
    for (let column = 1; column <= columns; column++) {
      if (covered.has(`${row.number}:${column}`)) continue;
      const cell = cells[column - 1];
      row.cells.push({ column, text: cell?.text ?? "", formula: cell?.formula, ...spans.get(`${row.number}:${column}`) });
    }
  }
  return { columns, rows };
}
