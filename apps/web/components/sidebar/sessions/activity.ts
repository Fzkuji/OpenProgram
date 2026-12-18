/**
 * Activity — what the sidebar's bell shows in place of the project list:
 * the conversations of the last 7 days that need the user's eye, newest
 * first, grouped Today / Yesterday / then by date. Codex's sidebar bell
 * is the reference (docs/reference/design/ui/sidebar/activity-view.html).
 *
 * A conversation qualifies with the same state its status marker shows:
 * waiting for the user, running, failed and not yet seen, or finished and
 * not yet seen. Archived conversations never do.
 */

import type { ConvSummary } from "@/lib/session-store/types";
import type { ViewContent, ViewSpec } from "@/lib/session-store/conversation-views";
import { activityTs, dateFormat, type LegacyConv } from "./helpers";
import { LIST_FIELDS } from "./sections";

/** The marker states that put a conversation in Activity. */
export type ActivityState = "needs_input" | "working" | "failed" | "unread";

export const ACTIVITY_DAYS = 7;

/** The state a conversation's marker shows when it belongs in Activity,
 *  else null. Same priority as the row's marker: waiting outranks running,
 *  running outranks an unread result. */
export function activityState(conv: LegacyConv, running: boolean): ActivityState | null {
  if (conv.archived) return null;
  if (conv.status === "needs_input") return "needs_input";
  if (running) return "working";
  if (conv.unread) return conv.status === "failed" ? "failed" : "unread";
  return null;
}

export interface ActivitySection {
  key: string;
  label: string;
  rows: readonly ConvSummary[];
}

function dayStart(ts: number): number {
  const d = new Date(ts * 1000);
  return new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
}

/** Activity as a live view: its conversations by the calendar day of their
 *  last activity, newest first. */
export function activityView(isRunning: (id: string) => boolean): ViewSpec {
  const days = ACTIVITY_DAYS * 86400;
  return {
    fields: LIST_FIELDS,
    groupOf: (row) => {
      const at = activityTs(row);
      if (at < Date.now() / 1000 - days || !activityState(row as LegacyConv, isRunning(row.id))) return null;
      return String(dayStart(at));
    },
    compare: (a, b) => activityTs(b) - activityTs(a),
    until: (row) => activityTs(row) + days,
  };
}

/** Activity's days, the newest first, with the label each has `today`. */
export function activitySections(
  list: ViewContent,
  o: { today: number; locale: string; labels: { today: string; yesterday: string } },
): ActivitySection[] {
  const today = dayStart(o.today);
  const dayFormat = dateFormat(o.locale, { month: "short", day: "numeric" });
  return [...list.groups.values()]
    .sort((a, b) => Number(b.key) - Number(a.key))
    .map(({ key, rows }) => {
      const ago = Math.round((today - Number(key)) / 86_400_000);
      return {
        key: `day-${key}`,
        label: ago <= 0 ? o.labels.today : ago === 1 ? o.labels.yesterday : dayFormat.format(new Date(Number(key))),
        rows,
      };
    });
}
