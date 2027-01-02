import { create } from 'zustand';

import type { HistoryDirection, HistoryPage } from '@/lib/chat/transcript/model/history-window';
import { positionOf } from '@/lib/chat/transcript/model/resume';
import type { ChatMsg } from '@/lib/chat/transcript/model/rows';
import type { Since } from '@/lib/chat/transcript/model/wire-types.generated';

/** The read protocol this client speaks: whole turns and a numbered window. */
export const HISTORY_PROTOCOL = 3;

export type { HistoryPage };

/** Whether this view came from a read: rows without a window are leftovers. */
export function holdsHistoryWindow(page: HistoryPage | undefined): boolean {
  return page?.revision !== undefined;
}
export interface HistoryState extends HistoryPage {
  generation: number;
  revisionConnection: number;
  /** A change was not taken in: until a whole read, `stamp` stays before it. */
  isBehind?: boolean;
  loading: boolean;
  /** Direction of the in-flight history request, when `loading` is true. */
  loadingDirection?: HistoryDirection | null;
  error: boolean;
}
let generation = 0;
let connection = 0;

/** Revisions are local to a Worker process. Keep cached rows on reconnect
 * until a read or ordered update establishes the new sequence. */
export function beginHistoryConnection(): void {
  connection += 1;
}

/** Mark one session's revision sequence as reset (e.g. a remote Worker
 *  restarted while the local socket stayed open) so a lower revision is
 *  accepted and the next `load_session` requests incremental `since` resume. */
export function resetSessionHistoryConnection(id: string): void {
  useSessionHistory.setState(s => {
    const current = s.pages[id];
    if (!current || current.revisionConnection === -1) return s;
    return { pages: { ...s.pages, [id]: { ...current, revisionConnection: -1 } } };
  });
}

/** True when `id` was reset and awaits a fresh read to establish a new revision sequence. */
export function isHistoryConnectionReset(id: string): boolean {
  return useSessionHistory.getState().pages[id]?.revisionConnection === -1;
}

/** Where a view stands that an earlier connection kept current: the read that
 *  brings it back asks for what changed since. Undefined when the view was
 *  read on this connection, or its newest turns are not held. */
export function positionHeld(id: string, rows: Iterable<ChatMsg>): Since | undefined {
  const page = useSessionHistory.getState().pages[id];
  if (!page?.stamp || !page.first || !page.last || page.after || page.revisionConnection === connection) return undefined;
  return positionOf(page.stamp, page.first, page.last, rows);
}
/** Whether every change of the turns this view holds has reached it, so that a
 *  read of the newest ones can stand behind them. */
export function isKeptCurrent(id: string): boolean {
  const page = useSessionHistory.getState().pages[id];
  return holdsHistoryWindow(page) && page.revisionConnection === connection && !page.isBehind;
}
/** A change did not reach this view, and a read is on its way. */
export function noteBehind(id: string): void {
  const page = useSessionHistory.getState().pages[id];
  if (page && !page.isBehind) updateSessionHistory(id, page.generation, { isBehind: true });
}
/** The view cannot take what changed: its next read is a whole one. */
export function forgetPosition(id: string): void {
  const page = useSessionHistory.getState().pages[id];
  if (page) updateSessionHistory(id, page.generation, { stamp: undefined });
}

export function staleHistoryRead(id: unknown, incoming: unknown): boolean {
  const current = typeof id === 'string' ? useSessionHistory.getState().pages[id] : undefined;
  const next = (incoming as HistoryPage | undefined)?.revision;
  return current?.revisionConnection === connection
    && current.revision !== undefined && typeof next === 'number' && next < current.revision;
}

export const useSessionHistory = create<{ pages: Record<string, HistoryState> }>(() => ({ pages: {} }));
export function registerSessionHistory(id: string, history?: HistoryPage) {
  useSessionHistory.setState(s => ({ pages: { ...s.pages, [id]: {
    ...history,
    head_id: history?.head_id ?? null, before: history?.before ?? null,
    generation: ++generation, revisionConnection: connection, loading: false, loadingDirection: null, error: false,
  } } }));
}
export function updateSessionHistory(id: string, expected: number, patch: Partial<HistoryState>): boolean {
  let accepted = false;
  useSessionHistory.setState(s => {
    const current = s.pages[id];
    if (!current || current.generation !== expected) return s;
    accepted = true;
    const revisionConnection = patch.revision === undefined ? current.revisionConnection : connection;
    return { pages: { ...s.pages, [id]: { ...current, ...patch, revisionConnection } } };
  });
  return accepted;
}
