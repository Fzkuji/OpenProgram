/**
 * Live views of the conversation table: sorted groups and totals that take
 * in each change as it comes.
 *
 * A view is brought up to date when it is read (`sync`), from the table's
 * change log, and hands out what it holds as a value (`ViewContent`): the
 * same one until something in it changes, so React and its compiler can
 * remember what they made of it. One changed conversation leaves its old place and takes its
 * new one by binary search; the groups it did not touch stay the same
 * objects, so what draws them has nothing to do. A view starts over only
 * when the table is another one, when the log no longer reaches back to
 * where the view was, or when its time is up (`until`).
 */
import { conversationChanges, tableVersion, type ConversationTable } from "./conversation-table";
import type { ConvSummary } from "./types";

export interface ConversationGroup {
  key: string;
  /** In the view's order; another array whenever the group changed. */
  rows: readonly ConvSummary[];
  /** The rows `spec.marked` picks, in the same order. */
  marked: readonly ConvSummary[];
}

export interface ViewSpec {
  /** The group a conversation belongs to, or null when the view leaves it out. */
  groupOf: (row: ConvSummary) => string | null;
  /** The order inside a group. Rows it calls equal keep the table's order. */
  compare: (a: ConvSummary, b: ConvSummary) => number;
  /** Rows a shortened group still shows wherever they are. */
  marked?: (row: ConvSummary) => boolean;
  /** When (epoch seconds) time alone moves the row or takes it out. */
  until?: (row: ConvSummary) => number;
  /** The fields the view depends on: a change of others is no change here. */
  fields: readonly (keyof ConvSummary)[];
}

interface Place {
  row: ConvSummary;
  /** The row the order reads: an earlier one while the view is held. */
  sorted: ConvSummary;
  group: string | null;
  marked: boolean;
}

const EMPTY: readonly ConvSummary[] = [];

export interface ViewContent {
  readonly groups: ReadonlyMap<string, ConversationGroup>;
  /** The conversations in the groups. */
  readonly size: number;
}

export class ConversationView {
  content: ViewContent = { groups: new Map(), size: 0 };

  private table: ConversationTable | null = null;
  private seen = 0;
  private places = new Map<string, Place>();
  private sequence = new Map<string, number>();
  private arrivals = 0;
  private expires = Infinity;
  private held = false;
  private moved = new Set<string>();
  private listeners = new Set<() => void>();

  private readonly spec: ViewSpec;

  constructor(spec: ViewSpec) {
    this.spec = spec;
  }

  /** The view of `table` as it is now. */
  sync(table: ConversationTable, nowTs = Date.now() / 1000): ViewContent {
    const changes = table === this.table && nowTs < this.expires ? conversationChanges(table, this.seen) : null;
    if (!changes) this.rebuild(table);
    else if (changes.length) this.apply(() => { for (const change of changes) this.place(change.id, change.after); });
    this.table = table;
    this.seen = tableVersion(table);
    return this.content;
  }

  /** Places these conversations again: something the spec reads beside the
   *  row changed for them (a run started). */
  touch(ids: Iterable<string>): void {
    this.apply(() => {
      for (const id of ids) {
        const place = this.places.get(id);
        if (place) this.place(id, place.row, true);
      }
    });
  }

  /** While held, rows keep their places as activity changes what they sort
   *  by; a new conversation takes its sorted place and one the user pins
   *  or places moves at once. Released, the moved rows sort again. */
  hold(on: boolean): void {
    if (this.held === on) return;
    this.held = on;
    if (on || !this.moved.size) return;
    const moved = [...this.moved];
    this.moved.clear();
    this.touch(moved);
    for (const listener of this.listeners) listener();
  }

  /** Calls `listener` when rows move that no change of the table moved. */
  subscribe(listener: () => void): () => void {
    this.listeners.add(listener);
    return () => { this.listeners.delete(listener); };
  }

  groupOf(id: string): string | null {
    return this.places.get(id)?.group ?? null;
  }

  /** Where the conversation is in `rows`, one of this view's arrays. */
  indexIn(rows: readonly ConvSummary[], id: string): number {
    const place = this.places.get(id);
    if (!place) return -1;
    const at = this.locate(rows, place.sorted, id);
    return rows[at]?.id === id ? at : -1;
  }

  private order(a: ConvSummary, aId: string, b: ConvSummary, bId: string): number {
    return this.spec.compare(a, b) || (this.sequence.get(aId) ?? 0) - (this.sequence.get(bId) ?? 0);
  }

  /** The first index whose row does not sort before `row`. */
  private locate(rows: readonly ConvSummary[], row: ConvSummary, id: string): number {
    let low = 0;
    let high = rows.length;
    while (low < high) {
      const middle = (low + high) >> 1;
      const other = rows[middle].id;
      if (this.order(this.places.get(other)?.sorted ?? rows[middle], other, row, id) < 0) low = middle + 1;
      else high = middle;
    }
    return low;
  }

  private working: Map<string, { rows: ConvSummary[]; marked: ConvSummary[] }> | null = null;

  /** Runs `changes` on copies of the groups it touches, then shows them. */
  private apply(changes: () => void): void {
    this.working = new Map();
    changes();
    const working = this.working;
    this.working = null;
    if (!working.size) return;
    const groups = new Map(this.content.groups);
    let { size } = this.content;
    for (const [key, { rows, marked }] of working) {
      size += rows.length - (groups.get(key)?.rows.length ?? 0);
      if (rows.length) groups.set(key, { key, rows, marked });
      else groups.delete(key);
    }
    this.content = { groups, size };
  }

  private edit(key: string) {
    const working = this.working!;
    let group = working.get(key);
    if (!group) {
      const shown = this.content.groups.get(key);
      working.set(key, group = { rows: [...(shown?.rows ?? EMPTY)], marked: [...(shown?.marked ?? EMPTY)] });
    }
    return group;
  }

  private place(id: string, row: ConvSummary | undefined, again = false): void {
    const old = this.places.get(id);
    if (!row) {
      if (!old) return;
      if (old.group !== null) this.takeOut(old, id);
      this.places.delete(id);
      this.moved.delete(id);
      this.sequence.delete(id);
      return;
    }
    if (old && !again && this.spec.fields.every((field) => old.row[field] === row[field])) return;
    if (!old) this.sequence.set(id, this.arrivals++);
    const group = row.private ? null : this.spec.groupOf(row);
    const stays = this.held && old && !!old.row.pinned === !!row.pinned && old.row.sort_at === row.sort_at;
    if (stays && old.sorted !== row) this.moved.add(id);
    else this.moved.delete(id);
    const next: Place = {
      row, group, sorted: stays ? old.sorted : row, marked: group !== null && !!this.spec.marked?.(row),
    };
    if (this.spec.until && group !== null) this.expires = Math.min(this.expires, this.spec.until(row));
    if (old && old.group === group && group !== null && old.marked === next.marked
      && (old.sorted === next.sorted || this.spec.compare(old.sorted, next.sorted) === 0)) {
      if (old.row === row) { this.places.set(id, next); return; }
      // In the same place: the row alone is replaced.
      const { rows, marked } = this.edit(group);
      rows[this.locate(rows, old.sorted, id)] = row;
      if (next.marked) marked[this.locate(marked, old.sorted, id)] = row;
      this.places.set(id, next);
      return;
    }
    if (old && old.group !== null) this.takeOut(old, id);
    this.places.set(id, next);
    if (group === null) return;
    const { rows, marked } = this.edit(group);
    rows.splice(this.locate(rows, next.sorted, id), 0, row);
    if (next.marked) marked.splice(this.locate(marked, next.sorted, id), 0, row);
  }

  private takeOut(place: Place, id: string): void {
    const { rows, marked } = this.edit(place.group!);
    rows.splice(this.locate(rows, place.sorted, id), 1);
    if (place.marked) marked.splice(this.locate(marked, place.sorted, id), 1);
  }

  private rebuild(table: ConversationTable): void {
    const { spec } = this;
    const groups = new Map<string, { key: string; rows: ConvSummary[]; marked: ConvSummary[] }>();
    this.places.clear();
    this.sequence.clear();
    this.moved.clear();
    this.arrivals = 0;
    this.expires = Infinity;
    let size = 0;
    for (const id in table) {
      const row = table[id];
      const group = row.private ? null : spec.groupOf(row);
      const marked = group !== null && !!spec.marked?.(row);
      this.places.set(id, { row, sorted: row, group, marked });
      this.sequence.set(id, this.arrivals++);
      if (group === null) continue;
      if (spec.until) this.expires = Math.min(this.expires, spec.until(row));
      let into = groups.get(group);
      if (!into) groups.set(group, into = { key: group, rows: [], marked: [] });
      into.rows.push(row);
      size += 1;
    }
    for (const group of groups.values()) {
      group.rows.sort(spec.compare);
      if (spec.marked) group.marked = group.rows.filter((row) => this.places.get(row.id)!.marked);
    }
    this.content = { groups, size };
  }
}

/** Last activity, else creation: what "recent" means for a conversation. */
export function activityTs(row: { updated_at?: number; created_at?: number }): number {
  return row.updated_at || row.created_at || 0;
}

const recent = new ConversationView({
  groupOf: (row) => (row.archived ? null : "active"),
  compare: (a, b) => activityTs(b) - activityTs(a),
  fields: ["title", "created_at", "updated_at", "agent_id", "source", "peer_display", "channel", "harness", "model",
    "account_id", "peer", "preview", "pinned", "archived", "group", "unread", "project", "project_id", "sort_at", "sort_since"],
});

/** The conversations that are not archived, newest activity first. */
export function recentConversations(table: ConversationTable): readonly ConvSummary[] {
  return recent.sync(table).groups.get("active")?.rows ?? EMPTY;
}

/** Waiting for the user, or failed and not looked at since. */
export function needsAttention(row: ConvSummary): boolean {
  return !row.archived && (row.status === "needs_input" || (row.status === "failed" && !!row.unread));
}

/** What the whole list adds up to. Every field keeps its identity until it changes. */
export interface ConversationTotals {
  count: number;
  archived: number;
  /** Conversations (not archived) that wait for the user. */
  needsInput: number;
  /** Conversations that wait for the user, or failed and were not looked at since. */
  attention: ReadonlySet<string>;
  /** Conversations (not archived) with a result nobody has read. */
  unread: ReadonlySet<string>;
  /** The names of the user's own groups, sorted. */
  groups: readonly string[];
  /** The computers that have conversations (not archived), by id; one that names none is on this computer. */
  machines: ReadonlySet<string>;
}

const totals = new class {
  private table: ConversationTable | null = null;
  private seen = 0;
  private named = new Map<string, number>();
  private hosted = new Map<string, number>();
  value: ConversationTotals = { count: 0, archived: 0, needsInput: 0, attention: new Set(), unread: new Set(), groups: [], machines: new Set() };

  sync(table: ConversationTable): ConversationTotals {
    let changes = table === this.table ? conversationChanges(table, this.seen) : null;
    if (!changes) {
      this.named.clear();
      this.hosted.clear();
      this.value = { count: 0, archived: 0, needsInput: 0, attention: new Set(), unread: new Set(), groups: [], machines: new Set() };
      changes = Object.entries(table).map(([id, after]) => ({ id, after }));
    }
    this.table = table;
    this.seen = tableVersion(table);
    if (!changes.length) return this.value;
    const next = { ...this.value };
    let unread: Set<string> | null = null;
    let attention: Set<string> | null = null;
    let named = false;
    let moved = false;
    const listed = (row?: ConvSummary) => (row?.private ? undefined : row);
    for (const change of changes) {
      const { id } = change;
      const [before, after] = [listed(change.before), listed(change.after)];
      next.count += Number(!!after) - Number(!!before);
      next.archived += Number(!!after?.archived) - Number(!!before?.archived);
      const waits = (row?: ConvSummary) => Number(!!row && !row.archived && row.status === "needs_input");
      next.needsInput += waits(after) - waits(before);
      const needs = !!after && needsAttention(after);
      if (needs !== (attention ?? next.attention).has(id)) {
        attention ??= new Set(next.attention);
        if (needs) attention.add(id);
        else attention.delete(id);
      }
      const isUnread = !!after && !!after.unread && !after.archived;
      if (isUnread !== (unread ?? next.unread).has(id)) {
        unread ??= new Set(next.unread);
        if (isUnread) unread.add(id);
        else unread.delete(id);
      }
      const host = (row?: ConvSummary) => (row && !row.archived ? row.machine_id || "local" : "");
      const [from, to] = [host(before), host(after)];
      if (from !== to) {
        const left = (this.hosted.get(from) ?? 0) - 1;
        if (from && left > 0) this.hosted.set(from, left);
        else if (from) moved = this.hosted.delete(from) || moved;
        if (to) {
          moved ||= !this.hosted.has(to);
          this.hosted.set(to, (this.hosted.get(to) ?? 0) + 1);
        }
      }
      if ((before?.group || "") !== (after?.group || "")) {
        named = true;
        if (before?.group) {
          const left = (this.named.get(before.group) ?? 1) - 1;
          if (left) this.named.set(before.group, left);
          else this.named.delete(before.group);
        }
        if (after?.group) this.named.set(after.group, (this.named.get(after.group) ?? 0) + 1);
      }
    }
    if (moved) next.machines = new Set(this.hosted.keys());
    if (unread) next.unread = unread;
    if (attention) next.attention = attention;
    if (named) {
      const groups = [...this.named.keys()].sort((a, b) => a.localeCompare(b));
      if (groups.length !== next.groups.length || groups.some((name, index) => name !== next.groups[index])) next.groups = groups;
    }
    return this.value = next;
  }
}();

/** The list's totals, for a selector: `conversationTotals(s.conversations).archived`. */
export function conversationTotals(table: ConversationTable): ConversationTotals {
  return totals.sync(table);
}
