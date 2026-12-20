/**
 * The one state a conversation is in, as its status marker shows it. The
 * buttons over the list (list-toolbar.tsx), a project's mark and the details
 * at the foot all read it, so no two of them disagree
 * (docs/reference/design/ui/sidebar/activity-view.html).
 */

import type { LegacyConv } from "./helpers";

export type ActivityState = "needs_input" | "working" | "failed" | "unread";

/** The state a conversation's marker shows, or null when there is nothing to
 *  say. Waiting outranks running, running outranks an unread result. */
export function activityState(conv: LegacyConv, running: boolean): ActivityState | null {
  if (conv.archived) return null;
  if (conv.status === "needs_input") return "needs_input";
  if (running) return "working";
  if (conv.unread) return conv.status === "failed" ? "failed" : "unread";
  return null;
}
