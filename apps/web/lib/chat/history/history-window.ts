import type { HistoryPage } from './session-history.ts';

export const HISTORY_WINDOW_PAGES = 6;
export const HISTORY_WINDOW_BYTES = 8 * 1024 * 1024;
export type HistoryDirection = 'older' | 'newer' | 'around' | 'latest';
export type HistoryRow = { id?: unknown; [key: string]: unknown };
export type WireTurn = { id: string; rows: HistoryRow[] };
export type TurnWindow = HistoryPage & { revision: number; start: number; end: number; total: number };
/** A held row is its id and the id of its turn. */
interface Chunk { history: HistoryPage; messages: HistoryRow[]; bytes: number; turnIds?: string[] }

/** Contiguous pages of whole turns, so eviction never splits a turn. A chunk
 *  holds row ids; the bodies live in the session store. */
export class HistoryWindow {
  private chunks: Chunk[] = [];
  get messages(): HistoryRow[] { return this.chunks.flatMap(p => p.messages); }
  get rowIds(): string[] { return this.messages.map(m => m.id as string); }
  get pageCount(): number { return this.chunks.length; }
  get bytes(): number { return this.chunks.reduce((n, p) => n + p.bytes, 0); }
  get history(): HistoryPage | undefined {
    const first = this.chunks[0], last = this.chunks.at(-1);
    return first && last ? { ...last.history, start: first.history.start, before: first.history.before } : undefined;
  }
  /** Place a page of turns by its position. A page that neither touches nor
   *  overlaps what is held is dropped, and this returns false. A page reply
   *  never moves the window's revision. */
  addTurns(turns: WireTurn[], page: TurnWindow, direction: HistoryDirection, anchor?: string): boolean {
    const held = this.history;
    const replaces = direction === 'around' || direction === 'latest' || !held;
    if (!replaces && (page.end < (held.start ?? 0) || page.start > (held.end ?? 0))) return false;
    if (replaces) this.chunks = [];
    const taken = new Set(this.chunks.flatMap(p => p.turnIds ?? []));
    const fresh = turns.map((turn, at) => ({ turn, at })).filter(({ turn }) => !taken.has(turn.id));
    this.pushTurns(fresh, page, replaces ? page.revision : held?.revision);
    this.evict(direction, anchor);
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
    const held = this.history;
    if (!held || page.start <= (held.start ?? 0) || page.start > (held.end ?? 0)) return false;
    const placed = new Map<number, string>();
    for (const chunk of this.chunks) {
      const start = chunk.history.start ?? 0;
      const ids = chunk.turnIds;
      if (!ids || ids.length !== (chunk.history.end ?? 0) - start) return false;
      ids.forEach((id, at) => placed.set(start + at, id));
    }
    let shared = 0;
    for (let at = 0; at < turns.length; at += 1) {
      const id = placed.get(page.start + at);
      if (id === undefined) continue;
      if (id !== turns[at].id) return false;
      shared += 1;
    }
    if (!shared) return false;
    const older: Chunk[] = [];
    for (const chunk of this.chunks) {
      const start = chunk.history.start ?? 0;
      const ids = chunk.turnIds!;
      if (start >= page.start) break;
      const keep = Math.min(ids.length, page.start - start);
      if (keep === ids.length) { older.push(chunk); continue; }
      const kept = new Set(ids.slice(0, keep));
      if (chunk.messages.some(m => typeof m.turn !== 'string')) return false;
      const messages = chunk.messages.filter(m => kept.has(m.turn as string));
      older.push({
        history: { ...chunk.history, end: start + keep, after: ids[keep - 1] },
        messages, turnIds: ids.slice(0, keep),
        bytes: Math.round(chunk.bytes * (messages.length / Math.max(1, chunk.messages.length))),
      });
    }
    this.chunks = older;
    this.pushTurns(turns.map((turn, at) => ({ turn, at })), page, page.revision);
    // The newest page was just read: what gives way is the oldest.
    this.evict('newer');
    return true;
  }

  private pushTurns(fresh: { turn: WireTurn; at: number }[], page: TurnWindow, revision: number | undefined): void {
    if (!fresh.length) return;
    const start = page.start + fresh[0].at, end = page.start + fresh[fresh.length - 1].at + 1;
    const history: HistoryPage = {
      ...page, start, end, revision,
      before: start > 0 ? fresh[0].turn.id : null,
      after: end < page.total ? fresh[fresh.length - 1].turn.id : null,
    };
    const rows = fresh.flatMap(({ turn }) => turn.rows);
    this.chunks.push({
      history, messages: fresh.flatMap(({ turn }) => turn.rows.map(row => ({ id: row.id, turn: turn.id }))),
      turnIds: fresh.map(({ turn }) => turn.id),
      bytes: new TextEncoder().encode(JSON.stringify(rows)).length,
    });
  }

  holdsTurn(turnId: string): boolean {
    return this.chunks.some((chunk) => chunk.turnIds?.includes(turnId));
  }

  /** New rows drawn inside held turns, placed in the window after their row. */
  noteRows(added: { turnId: string; afterRowId: string | null; rowId: string }[]): void {
    for (const { turnId, afterRowId, rowId } of added) {
      const chunk = this.chunks.find((p) => afterRowId !== null && p.messages.some((m) => m.id === afterRowId)) ?? this.chunks.at(-1);
      if (!chunk) continue;
      const after = afterRowId === null ? -1 : chunk.messages.findIndex((m) => m.id === afterRowId);
      chunk.messages.splice(after >= 0 ? after + 1 : chunk.messages.length, 0, { id: rowId, turn: turnId });
    }
  }

  /** New turns past the newest held, from numbered updates. */
  noteTurns(turns: WireTurn[], turnsPastWindow = 0): void {
    const last = this.chunks.at(-1);
    if (!last) return;
    for (const turn of turns) {
      last.turnIds = [...(last.turnIds ?? []), turn.id];
      last.messages = [...last.messages, ...turn.rows.map((row) => ({ id: row.id, turn: turn.id }))];
      last.bytes += new TextEncoder().encode(JSON.stringify(turn.rows)).length;
    }
    const added = turns.length + turnsPastWindow;
    if (added) last.history = { ...last.history, end: (last.history.end ?? 0) + turns.length, total: (last.history.total ?? 0) + added };
  }

  private evict(direction: HistoryDirection, anchor?: string): void {
    this.chunks.sort((a,b) => (a.history.start ?? 0) - (b.history.start ?? 0));
    while (this.chunks.length > 1 && (this.pageCount > HISTORY_WINDOW_PAGES || this.bytes > HISTORY_WINDOW_BYTES)) {
      const front = direction === 'newer';
      const index = front ? 0 : this.chunks.length - 1;
      const containsAnchor = (p: Chunk) => !!anchor && p.messages.some(m => m.id === anchor);
      if (containsAnchor(this.chunks[index])) {
        this.chunks.splice(front ? this.chunks.length - 1 : 0, 1);
      } else this.chunks.splice(index, 1);
    }
  }
}
