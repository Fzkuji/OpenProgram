import { create } from 'zustand';

import type { HistoryDirection } from './history-window';

/** The read protocol this client speaks: whole turns and a numbered window. */
export const HISTORY_PROTOCOL = 3;

export interface HistoryPage {
  head_id: string | null; before: string | null; after?: string | null;
  revision?: number; start?: number; end?: number; total?: number;
}

/** Whether this view came from a read: rows without a window are leftovers. */
export function holdsHistoryWindow(page: HistoryPage | undefined): boolean {
  return page?.revision !== undefined;
}
export interface HistoryState extends HistoryPage {
  generation: number;
  revisionConnection: number;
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
