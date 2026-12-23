import type { TranscriptChange } from './wire-types.generated.ts';

export const HISTORY_WINDOW_PAGES = 6;
export const HISTORY_WINDOW_BYTES = 8 * 1024 * 1024;
/** What one page holds. A page the server sends is cut there
 *  (PAGE_TURNS / PAGE_BYTES, transcript/reader.py), and turns arriving live
 *  fill the newest page to the same size before they start another. */
export const HISTORY_PAGE_TURNS = 25;
export const HISTORY_PAGE_BYTES = 512 * 1024;
export interface HistoryPage {
  head_id: string | null; before: string | null; after?: string | null;
  revision?: number; start?: number; end?: number; total?: number;
  /** Up to which change of the record the newest turns are held. */
  stamp?: string;
  /** The first and the last turn held. */
  first?: string; last?: string;
  /** Said by a read: the turns before its first are as this client has them. */
  joins?: boolean;
}
export type HistoryDirection = 'older' | 'newer' | 'around' | 'latest';
export type HistoryRow = { id?: unknown; [key: string]: unknown };
export type WireTurn = { id: string; rows: HistoryRow[] };
export type TurnWindow = HistoryPage & { revision: number; start: number; end: number; total: number };

/** A held turn: its rows' ids in order, each with the size it was sent at. */
interface HeldTurn { id: string; rows: Map<string, number> }
interface Page { turns: HeldTurn[]; bytes: number }

const encoder = new TextEncoder();

/** What a value weighs against HISTORY_WINDOW_BYTES: its size as sent. */
function wireBytes(value: unknown): number {
  return encoder.encode(JSON.stringify(value)).length;
}

function heldTurn(turn: WireTurn): HeldTurn {
  return { id: turn.id, rows: new Map(turn.rows.map(row => [row.id as string, wireBytes(row)])) };
}

function turnBytes(turn: HeldTurn): number {
  let bytes = 0;
  for (const size of turn.rows.values()) bytes += size;
  return bytes;
}

function pageOf(turns: HeldTurn[]): Page {
  return { turns, bytes: turns.reduce((sum, turn) => sum + turnBytes(turn), 0) };
}

/** The turns of one branch this client holds: a run of whole turns from
 *  `start` on, kept as pages. It names rows; their bodies live in the
 *  session store. The run has one size limit, HISTORY_WINDOW_PAGES pages and
 *  HISTORY_WINDOW_BYTES bytes, whichever way its turns came, read or live. */
export class HistoryWindow {
  private pages: Page[] = [];
  private start = 0;
  private total = 0;
  private headId: string | null = null;
  private revision: number | undefined;
  private stamp: string | undefined;
  /** Rows still drawn although their turn left the window: a reply that was
   *  running then. They go with the next change of the window that finds
   *  them finished. */
  outlived = new Set<string>();

  get rowIds(): string[] { return this.turns().flatMap(turn => [...turn.rows.keys()]); }
  get pageCount(): number { return this.pages.length; }
  get bytes(): number { return this.pages.reduce((sum, page) => sum + page.bytes, 0); }
  /** The window holds more than its limit, and more than one page to drop. */
  get isOver(): boolean {
    return this.pages.length > 1 && (this.pages.length > HISTORY_WINDOW_PAGES || this.bytes > HISTORY_WINDOW_BYTES);
  }
  get history(): HistoryPage | undefined {
    const first = this.pages[0]?.turns[0], last = this.pages.at(-1)?.turns.at(-1);
    if (!first || !last) return undefined;
    const end = this.end;
    return {
      head_id: this.headId, revision: this.revision, stamp: this.stamp, start: this.start, end, total: this.total,
      first: first.id, last: last.id,
      before: this.start > 0 ? first.id : null, after: end < this.total ? last.id : null,
    };
  }

  private get end(): number { return this.pages.reduce((at, page) => at + page.turns.length, this.start); }
  private turns(): HeldTurn[] { return this.pages.flatMap(page => page.turns); }

  private find(turnId: string): { page: Page; turn: HeldTurn } | undefined {
    // From the newest page: an update names a recent turn.
    for (let at = this.pages.length - 1; at >= 0; at -= 1) {
      const turn = this.pages[at].turns.findLast(held => held.id === turnId);
      if (turn) return { page: this.pages[at], turn };
    }
    return undefined;
  }

  /** Place a page of turns by its position. A page that neither touches nor
   *  overlaps what is held is dropped, and this returns false. A page reply
   *  never moves the window's revision. */
  addTurns(turns: WireTurn[], page: TurnWindow, direction: HistoryDirection, anchor?: string): boolean {
    const replaces = direction === 'around' || direction === 'latest' || !this.pages.length;
    if (!replaces && (page.end < this.start || page.start > this.end)) return false;
    if (replaces) this.replaceWith([], page);
    const held = new Set(this.turns().map(turn => turn.id));
    const fresh = turns.filter(turn => !held.has(turn.id)).map(heldTurn);
    if (page.start < this.start) {
      if (fresh.length) this.pages.unshift(pageOf(fresh));
      this.start -= fresh.length;
    } else {
      if (fresh.length) this.pages.push(pageOf(fresh));
      this.total = page.total;
      this.headId = page.head_id;
    }
    this.evict(direction === 'older' ? 'older' : 'newer', anchor ? [anchor] : []);
    return true;
  }

  /** A whole read of the newest page for a window already held (a
   *  conversation opened again): the held turns older than the page stay,
   *  so the pages read before are not asked for again. Only when the page
   *  shares turns with the window and each shared turn sits at the same
   *  place, so both are of one branch; otherwise this returns false and
   *  nothing changes (the caller replaces the window). The page's own turns
   *  and revision replace what was held from its start on. */
  renewLatest(turns: WireTurn[], page: TurnWindow): boolean {
    if (!this.pages.length || page.start <= this.start || page.start >= this.end) return false;
    const held = this.turns();
    const from = page.start - this.start;
    if (held.slice(from).some((turn, at) => at < turns.length && turn.id !== turns[at].id)) return false;
    const older: Page[] = [];
    let left = from;
    for (const kept of this.pages) {
      if (left <= 0) break;
      older.push(left >= kept.turns.length ? kept : pageOf(kept.turns.slice(0, left)));
      left -= kept.turns.length;
    }
    // Read again and again with a turn or two more, the newest turns stay one page.
    const read = pageOf(turns.map(heldTurn)), last = older.at(-1);
    if (last && last.turns.length + read.turns.length <= HISTORY_PAGE_TURNS && last.bytes + read.bytes <= HISTORY_PAGE_BYTES) {
      older[older.length - 1] = { turns: [...last.turns, ...read.turns], bytes: last.bytes + read.bytes };
    } else older.push(read);
    this.replaceWith(older, { ...page, start: this.start });
    // The newest page was just read: what gives way is the oldest.
    this.evict('newer');
    return true;
  }

  private replaceWith(pages: Page[], page: TurnWindow): void {
    this.pages = pages;
    this.start = page.start;
    this.total = page.total;
    this.headId = page.head_id;
    this.revision = page.revision;
    this.stamp = page.stamp;
  }

  holdsTurn(turnId: string): boolean {
    return this.find(turnId) !== undefined;
  }

  /** A turn this window has placed: one it holds, or one it let go that is
   *  still drawn. Any other turn an update names is new to it. */
  knowsTurn(turnId: string): boolean {
    return this.outlived.has(turnId) || this.holdsTurn(turnId);
  }

  /** New rows drawn inside held turns, placed in their turn after their row. */
  noteRows(added: { turnId: string; afterRowId: string | null; rowId: string }[]): void {
    for (const { turnId, afterRowId, rowId } of added) {
      const turn = this.find(turnId)?.turn;
      if (!turn && this.outlived.has(turnId)) this.outlived.add(rowId);
      if (!turn || turn.rows.has(rowId)) continue;
      const rows = [...turn.rows];
      const after = rows.findIndex(([id]) => id === afterRowId);
      rows.splice(after >= 0 ? after + 1 : rows.length, 0, [rowId, 0]);
      turn.rows = new Map(rows);
    }
  }

  /** New turns past the newest held, from numbered updates. */
  noteTurns(turns: WireTurn[], turnsPastWindow = 0): void {
    if (!this.pages.length) return;
    for (const turn of turns.map(heldTurn)) {
      const last = this.pages.at(-1)!;
      if (last.turns.length >= HISTORY_PAGE_TURNS || last.bytes >= HISTORY_PAGE_BYTES) this.pages.push(pageOf([turn]));
      else {
        last.turns.push(turn);
        last.bytes += turnBytes(turn);
      }
    }
    this.total += turns.length + turnsPastWindow;
  }

  /** What an update weighs, for the turns held before it: a row sent whole
   *  weighs what it was sent at, and one given a part grows by the part
   *  until it is sent whole again (a reply's last write). */
  noteSizes(changes: readonly TranscriptChange[]): void {
    for (const change of changes) {
      if (change.kind === 'turn_upsert') for (const row of change.turn.rows) this.weigh(change.turn.id, row.id as string, () => wireBytes(row));
      else if (change.kind === 'row_upsert') this.weigh(change.turnId, change.row.id, () => wireBytes(change.row));
      else if (change.kind === 'item_upsert') this.weigh(change.turnId, change.rowId, (bytes) => bytes + wireBytes(change.item));
    }
  }

  private weigh(turnId: string, rowId: string | undefined, size: (bytes: number) => number): void {
    const held = this.find(turnId);
    const before = rowId === undefined ? undefined : held?.turn.rows.get(rowId);
    if (!held || rowId === undefined || before === undefined) return;
    const bytes = size(before);
    held.turn.rows.set(rowId, bytes);
    held.page.bytes += bytes - before;
  }

  /** Drop whole pages until the window fits its limit. The page farthest
   *  from every reader goes: a reader at the latest loses the oldest turns,
   *  one reading history loses the newest, and no reader loses the rows in
   *  view while a page without them is left to drop. With no reader, or one
   *  in the middle, what was just read stays (`kept`). */
  evict(kept: 'older' | 'newer', anchors: readonly string[] = []): void {
    while (this.isOver) {
      const read = this.pages.flatMap((page, at) =>
        page.turns.some(turn => anchors.some(id => turn.rows.has(id))) ? [at] : []);
      const above = read.length ? read[0] : 0;
      const below = read.length ? this.pages.length - 1 - read[read.length - 1] : 0;
      const oldest = above === below ? kept === 'newer' : above > below;
      const gone = oldest ? this.pages.shift()! : this.pages.pop()!;
      if (oldest) this.start += gone.turns.length;
    }
  }
}
