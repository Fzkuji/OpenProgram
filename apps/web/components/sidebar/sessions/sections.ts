import type { ConvSummary } from "@/lib/session-store/types";
import { needsAttention, type ViewContent, type ViewSpec } from "@/lib/session-store/conversation-views";
import { outsideAgent } from "@/lib/models/harnesses";
import type { RecentsView } from "@/lib/prefs/recents-view";
import type { Text } from "@/lib/i18n/format";
import { activityState } from "./activity";
import { activityTs, bucketKey, bucketLabel, bucketSortKey, labelFor, type LegacyConv } from "./helpers";

/* ---- sectioning --------------------------------------------------
 * The sidebar's list as a live view (lib/session-store/conversation-views.ts):
 * which conversations it shows, the section each is in and their order.
 * Sections mirror Claude's Recents:
 *   - by project → one per project (project-group.tsx draws them)
 *   - "state"    → Waiting / Failed / Working (a task running) / Completed
 *   - "none"     → date buckets (Pinned / Today / Past 7 days / months / years)
 *   - "flat"     → one run under "Recents"
 */

/** What the list shows, sorts and groups by. A change of another field
 *  (workspace_alignment, …) is no change of the list. */
export const LIST_FIELDS: readonly (keyof ConvSummary)[] = [
  "title", "preview", "pinned", "archived", "group", "updated_at", "sort_at", "sort_since", "created_at",
  "project", "project_id", "unread", "status", "channel", "harness", "model", "source", "origin", "machine_id",
];

/** What the view shows, apart from the conversations themselves. */
export interface ListQuery {
  /** "project" is the registry's folders; the others are RecentsGroupBy's. */
  groupBy: RecentsView["groupBy"];
  status: RecentsView["status"];
  source: RecentsView["source"];
  lastActivity: RecentsView["lastActivity"];
  show?: RecentsView["show"];
  sort: RecentsView["sort"];
  sortDirection: RecentsView["sortDirection"];
  /** Only this project's conversations. */
  onlyIn: ((row: ConvSummary) => boolean) | null;
  /** The project a conversation is in, or null before one is known. */
  projectOf: (row: ConvSummary) => string | null;
  /** Projects whose whole card already stands in the Pinned section (pinned project or pinned machine). */
  isPinnedProject?: (projectId: string) => boolean;
  isRunning: (id: string) => boolean;
  /** The day the date buckets count from (epoch seconds). */
  today: number;
}

const WINDOW_DAYS = { "1d": 1, "7d": 7, "30d": 30 } as const;

/** The time a conversation sorts by in its project's list: where it was
 *  dragged to, until it has activity of its own again. */
export function placedAt(row: ConvSummary): number {
  return row.sort_at && (row.updated_at || 0) <= (row.sort_since || 0) ? row.sort_at : activityTs(row);
}

export function listView(q: ListQuery): ViewSpec {
  const byProject = q.groupBy === "project";
  const window = q.lastActivity === "all" ? 0 : WINDOW_DAYS[q.lastActivity] * 86400;
  // Missing times count as the oldest (0), never as now: an old row without
  // one would otherwise come before a conversation just made.
  const sortTime = q.sort === "created" ? (row: ConvSummary) => row.created_at || 0 : byProject ? placedAt : activityTs;
  const sign = q.sortDirection === "asc" ? -1 : 1;
  return {
    fields: LIST_FIELDS,
    groupOf: (row) => {
      if (byProject || q.status === "active" ? row.archived : q.status === "archived" && !row.archived) return null;
      if (q.source === "openprogram" && (row.channel || outsideAgent(row))) return null;
      if (q.source === "external" && !outsideAgent(row)) return null;
      if (q.source === "channel" && !row.channel) return null;
      if (window && activityTs(row) < Date.now() / 1000 - window) return null;
      if (q.onlyIn && !q.onlyIn(row)) return null;
      // One that waits for the user is under "needs you", not here as well.
      if (q.show === "running" && (row.status === "needs_input" || !q.isRunning(row.id))) return null;
      if (q.show === "attention" && !needsAttention(row)) return null;
      if (q.show === "unread" && activityState(row as LegacyConv, q.isRunning(row.id)) !== "unread") return null;
      if (byProject) {
        const pid = q.projectOf(row);
        if (!row.pinned) return pid ?? "";
        if (!pid) return PINNED_CHATS;
        // Pinning a whole project (or its machine) is equivalent to pinning all
        // of its sessions: keep individually pinned chats inside that project's
        // card, and give partially pinned projects their own project card in Pinned.
        return q.isPinnedProject?.(pid) ? pid : pinnedProjectKey(pid);
      }
      if (q.groupBy === "state") {
        if (row.status === "needs_input") return "st_waiting";
        return q.isRunning(row.id) ? "st_working" : needsAttention(row) ? "st_failed" : "st_completed";
      }
      if (q.groupBy === "flat") return "flat";
      return row.pinned ? "pinned" : bucketSortKey(bucketKey(activityTs(row), q.today));
    },
    compare: (a, b) => {
      if (!!a.pinned !== !!b.pinned) return a.pinned ? -1 : 1;
      if (q.sort === "title") return -sign * labelFor(a, "").localeCompare(labelFor(b, ""));
      return sign * (sortTime(b) - sortTime(a));
    },
    // What a project's shortened list still shows (with the open chat).
    marked: byProject
      ? (row) => !!row.unread || row.status === "needs_input" || q.isRunning(row.id)
      : undefined,
    until: window ? (row) => activityTs(row) + window : undefined,
  };
}

/** By project, fallback group for pinned chats with no known project yet. */
export const PINNED_CHATS = "__pinned__";
/** Prefix for a partially pinned project card inside the Pinned section. */
export const PINNED_PROJECT_PREFIX = "__pinned__:";
export const pinnedProjectKey = (projectId: string): string => `${PINNED_PROJECT_PREFIX}${projectId}`;
export const isPinnedProjectKey = (key: string): boolean => key.startsWith(PINNED_PROJECT_PREFIX);
export const projectIdFromGroupKey = (key: string): string =>
  isPinnedProjectKey(key) ? key.slice(PINNED_PROJECT_PREFIX.length) : key;

export interface ListSection {
  key: string;
  label: string;
  rows: readonly ConvSummary[];
}

export function listSections(list: ViewContent, o: {
  groupBy: RecentsView["groupBy"];
  sortDirection: RecentsView["sortDirection"];
  today: number;
  text: Text;
  labels: { pinned: string; recents: string; today: string; past7: string; working: string; completed: string;
    waiting?: string; failed?: string };
}): ListSection[] {
  const section = (key: string, label: string): ListSection[] => {
    const rows = list.groups.get(key)?.rows;
    return rows ? [{ key, label, rows }] : [];
  };
  if (o.groupBy === "state") {
    return [...section("st_waiting", o.labels.waiting ?? ""), ...section("st_failed", o.labels.failed ?? ""),
      ...section("st_working", o.labels.working), ...section("st_completed", o.labels.completed)];
  }
  if (o.groupBy === "flat") return section("flat", o.labels.recents);
  const sign = o.sortDirection === "asc" ? -1 : 1;
  const buckets = [...list.groups.keys()].filter((key) => key !== "pinned").sort((a, b) => sign * a.localeCompare(b));
  return [
    ...section("pinned", o.labels.pinned),
    ...buckets.flatMap((key) => section(key,
      bucketLabel(bucketKey(activityTs(list.groups.get(key)!.rows[0]), o.today), o.text, o.labels))),
  ];
}

const firsts = new WeakMap<readonly ConvSummary[], readonly ConvSummary[]>();

/** The first `count` of `rows`: the same list for as long as both stay. */
export function firstRows(rows: readonly ConvSummary[], count: number): readonly ConvSummary[] {
  if (rows.length <= count) return rows;
  const last = firsts.get(rows);
  if (last?.length === count) return last;
  const first = rows.slice(0, count);
  firsts.set(rows, first);
  return first;
}
