/**
 * Which column of a wide list each project's card stands in.
 *
 * CSS columns share the cards out again whenever one of them changes its
 * height: folding a project, or a page of older chats coming in as the list is
 * scrolled, sent cards of every column somewhere else. Here a card is given a
 * column once, the shortest there is, and keeps it: what changes in a card
 * moves only the cards under it. A card changes its column when the user
 * carries it to another, or when the list gets another number of columns.
 */
/** Stored columns further apart than this are shared out anew, once, as the list opens. */
const UNEVEN_PX = 300;

/** `column`: it stands there and nowhere else. */
export interface Card { id: string; height: number; column?: number }
type Places = Map<string, number>;

export class ProjectColumns {
  /** By what the list shows and in how many columns. */
  private layouts = new Map<string, Places>();
  /** Each layout's columns as last drawn. */
  private drawn = new Map<string, string[][]>();
  private changed = false;

  constructor(stored: string | null = null) {
    try {
      for (const [layout, places] of Object.entries(JSON.parse(stored ?? "{}") as Record<string, Record<string, number>>)) {
        this.layouts.set(layout, new Map(Object.entries(places)));
      }
    } catch { /* nothing usable is stored: the cards are shared out */ }
  }

  /** The cards of each column, top to bottom in the order they came in. */
  arrange(layout: string, columns: number, cards: readonly Card[]): string[][] {
    const places = this.places(layout, columns, cards);
    for (const { id, column } of cards) if (column !== undefined) places.set(id, column);
    const heights = this.heights(places, columns, cards);
    for (const { id, height } of cards) {
      if (places.has(id)) continue;
      const column = heights.indexOf(Math.min(...heights));
      places.set(id, column);
      heights[column] += height;
      this.changed = true;
    }
    let out: string[][] = Array.from({ length: columns }, () => []);
    for (const { id } of cards) out[places.get(id)!].push(id);
    out = this.compact(places, columns, cards, out);
    this.drawn.set(layout, out);
    return out;
  }

  /** Never leave a leading/interior blank column (e.g. ``[[], [a], []]`` after unpinning
   *  sibling cards or loose pinned chats) or an empty column while another stacks 2+ cards. */
  private compact(places: Places, columns: number, cards: readonly Card[], out: string[][]): string[][] {
    const nonEmpty = out.filter((col) => col.length > 0);
    const target = Math.min(columns, cards.length);
    if (target === 0) return out;
    const hasGap = out.slice(0, nonEmpty.length).some((col) => col.length === 0);
    const underfilled = nonEmpty.length < target;
    if (!hasGap && !underfilled) return out;

    if (underfilled) {
      const fresh: Places = new Map();
      const heights = Array.from({ length: columns }, () => 0);
      for (const { id, height, column } of cards) {
        if (column !== undefined && column >= 0 && column < columns) {
          fresh.set(id, column);
          heights[column] += height;
        }
      }
      for (const { id, height } of cards) {
        if (fresh.has(id)) continue;
        const column = heights.indexOf(Math.min(...heights));
        fresh.set(id, column);
        heights[column] += height;
      }
      for (const [id, col] of fresh) places.set(id, col);
      this.changed = true;
      const rebuilt: string[][] = Array.from({ length: columns }, () => []);
      for (const { id } of cards) rebuilt[fresh.get(id)!].push(id);
      return rebuilt;
    }

    const shifted: string[][] = Array.from({ length: columns }, () => []);
    nonEmpty.forEach((colIds, nextCol) => {
      shifted[nextCol] = colIds;
      for (const id of colIds) places.set(id, nextCol);
    });
    this.changed = true;
    return shifted;
  }

  private places(layout: string, columns: number, cards: readonly Card[]): Places {
    const kept = this.layouts.get(layout);
    if (kept) {
      const fits = [...kept.values()].every((column) => Number.isInteger(column) && column >= 0 && column < columns);
      const heights = this.heights(kept, columns, cards);
      const even = this.drawn.has(layout) || Math.max(...heights) - Math.min(...heights) <= UNEVEN_PX;
      if (fits && even) return kept;
    }
    const places: Places = new Map();
    this.layouts.set(layout, places);
    return places;
  }

  private heights(places: Places, columns: number, cards: readonly Card[]): number[] {
    const heights = Array.from({ length: columns }, () => 0);
    for (const { id, height } of cards) {
      const column = places.get(id);
      if (column !== undefined && column < columns) heights[column] += height;
    }
    return heights;
  }

  /** `source` was carried to `target`: it stands in that column now. */
  stand(source: string, target: string): void {
    for (const places of this.layouts.values()) {
      const column = places.get(target);
      if (column !== undefined) places.set(source, column);
    }
    this.changed = true;
  }

  /** Record a row-aligned grid layout so keyboard up/down walks visual columns. */
  recordGrid(layout: string, columns: number, ids: readonly string[]): void {
    const out: string[][] = Array.from({ length: columns }, () => []);
    ids.forEach((id, index) => out[index % columns].push(id));
    this.drawn.set(layout, out);
  }

  /** The card over (-1) or under (1) this one in its column. */
  beside(id: string, step: -1 | 1): string | undefined {
    const column = [...this.drawn.values()].reverse().flat().find((ids) => ids.includes(id));
    return column?.[column.indexOf(id) + step];
  }

  /** What to store: the columns of the whole list, not of one that is filtered. Null when nothing changed. */
  toStore(): string | null {
    if (!this.changed) return null;
    this.changed = false;
    return JSON.stringify(Object.fromEntries([...this.layouts]
      .filter(([layout]) => !layout.includes("?"))
      .map(([layout, places]) => [layout, Object.fromEntries(places)])));
  }
}

/** The name of a layout. One that shows only some chats is told by what it asks for, after a "?". */
export const layoutName = (section: string, columns: number, filter: string): string => `${section}/${columns}${filter ? `?${filter}` : ""}`;
