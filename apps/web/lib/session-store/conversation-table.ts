/**
 * The conversations this client holds, as a table with a change log.
 *
 * The table is one object for as long as the conversations are the same
 * ones: a write puts the changed rows in their places and logs them, and
 * copies nothing. A row is never written into; a changed conversation is a
 * new row object, so `conversations[id]` can be selected like any state.
 * The table itself cannot: what needs more than one row reads the log,
 * through a live view (conversation-views.ts) or `conversationChanges`,
 * and pays for the rows that changed, not for the ones there are.
 *
 * A table put in its place whole (the list cleared, a test's fixture) has
 * a log of its own, so a reader sees that it is another one and starts over.
 */
import type { ConvSummary } from "./types";

export type ConversationTable = Readonly<Record<string, ConvSummary>>;

/** One conversation's row before and after a write; none when it was not there. */
export interface ConversationChange {
  id: string;
  before?: ConvSummary;
  after?: ConvSummary;
}

/** Changes kept for readers that are behind. One further behind than this
 *  reads the whole table again, which then costs it no more. */
export const LOG_LIMIT = 2000;

interface ChangeLog {
  /** The table's version: how many changes it has had. */
  version: number;
  /** The last changes, up to the version. */
  changes: ConversationChange[];
}

const logs = new WeakMap<ConversationTable, ChangeLog>();

function logOf(table: ConversationTable): ChangeLog {
  let log = logs.get(table);
  if (!log) logs.set(table, log = { version: 0, changes: [] });
  return log;
}

export function tableVersion(table: ConversationTable): number {
  return logOf(table).version;
}

/** What changed after `version`, oldest first, or null when the log no
 *  longer reaches back that far. */
export function conversationChanges(table: ConversationTable, version: number): readonly ConversationChange[] | null {
  const { version: now, changes } = logOf(table);
  const missed = now - version;
  if (missed === 0) return [];
  if (missed < 0 || missed > changes.length) return null;
  return changes.slice(changes.length - missed);
}

const rowsOf = new WeakMap<ConversationTable, { version: number; rows: readonly ConvSummary[] }>();

/** Every row but those of private chats, the same array until one changes: for a page that is about
 *  all of them while it is open (Chats, a search), as a selector:
 *  `conversationRows(s.conversations)`. A list that stays on screen reads a
 *  live view instead. */
export function conversationRows(table: ConversationTable): readonly ConvSummary[] {
  const version = tableVersion(table);
  let last = rowsOf.get(table);
  if (last?.version !== version) rowsOf.set(table, last = { version, rows: Object.values(table).filter((row) => !row.private) });
  return last.rows;
}

function sameRow(a: ConvSummary, b: ConvSummary): boolean {
  if (a === b) return true;
  const x = a as unknown as Record<string, unknown>;
  const y = b as unknown as Record<string, unknown>;
  for (const key in x) if (x[key] !== y[key] && key !== "workspace_alignment") return false;
  for (const key in y) if (!(key in x) && y[key] !== undefined) return false;
  return JSON.stringify(a.workspace_alignment) === JSON.stringify(b.workspace_alignment);
}

/** Puts `rows` in the table and takes `removed` out of it. Returns whether
 *  anything changed, and whether a conversation came or went. */
export function writeConversations(
  table: ConversationTable, rows: readonly ConvSummary[], removed: readonly string[] = [],
): { changed: boolean; membership: boolean } {
  const held = table as Record<string, ConvSummary>;
  const log = logOf(table);
  const start = log.version;
  let membership = false;
  const note = (change: ConversationChange) => {
    log.changes.push(change);
    log.version += 1;
  };
  for (const after of rows) {
    const before = held[after.id];
    if (before && sameRow(before, after)) continue;
    if (!before) membership = true;
    held[after.id] = after;
    note({ id: after.id, before, after });
  }
  for (const id of removed) {
    const before = held[id];
    if (!before) continue;
    membership = true;
    delete held[id];
    note({ id, before });
  }
  if (log.changes.length > LOG_LIMIT * 2) log.changes = log.changes.slice(-LOG_LIMIT);
  return { changed: log.version !== start, membership };
}

/** The server's totals after a change of single rows, computed before it is written.
 *
 *  The sidebar holds only the newest pages, so the totals cannot be counted from
 *  the rows held. A row that is not held is new only when it was created after the
 *  last page read ends; an older one is in the totals already. */
export function totalsAfter(
  state: { conversations: ConversationTable; totalActive: number; archivedCount: number;
    hasMoreSessions: boolean; nextSessionsCursor: number | null },
  rows: readonly ConvSummary[], removed: readonly string[] = [],
): { totalActive?: number; archivedCount?: number } {
  let active = 0, archived = 0;
  const count = (row: ConvSummary, by: number) => { if (row.archived) archived += by; else active += by; };
  for (const row of rows) {
    const held = state.conversations[row.id];
    if (held) count(held, -1);
    else if (state.hasMoreSessions && (row.created_at || 0) <= (state.nextSessionsCursor ?? 0)) continue;
    count(row, 1);
  }
  for (const id of new Set(removed)) if (state.conversations[id]) count(state.conversations[id], -1);
  return {
    ...(active ? { totalActive: Math.max(0, state.totalActive + active) } : {}),
    ...(archived ? { archivedCount: Math.max(0, state.archivedCount + archived) } : {}),
  };
}
