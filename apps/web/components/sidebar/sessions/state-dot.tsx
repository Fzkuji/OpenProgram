"use client";

import { Spinner } from "@/components/ui/spinner";
import type { ConvSummary } from "@/lib/session-store/types";
import { activityState, type ActivityState } from "./activity";
import type { LegacyConv } from "./helpers";

const COLOR: Record<Exclude<ActivityState, "working">, string> = {
  needs_input: "var(--status-needs-input)",
  failed: "var(--status-failed)",
  unread: "var(--status-unread)",
};
/** Which state speaks for a group that has several. */
const RANK: readonly ActivityState[] = ["needs_input", "failed", "working", "unread"];

/** The state a group of chats shows in one mark. `marked` is the group's
 *  rows that have any (listView), so the cost does not grow with the group. */
export function groupState(marked: readonly ConvSummary[], running: ReadonlySet<string>): ActivityState | undefined {
  let best = RANK.length;
  for (const row of marked) {
    const state = activityState(row as LegacyConv, running.has(row.id));
    if (state) best = Math.min(best, RANK.indexOf(state));
    if (best === 0) break;
  }
  return RANK[best];
}

/** One state as a small mark: a turning ring while something runs, else a dot. */
export function StateDot({ state, label, size = 8 }: { state: ActivityState; label?: string; size?: number }) {
  const named = label ? { role: "img", "aria-label": label, "data-tip": label } : { "aria-hidden": true };
  return state === "working" ? (
    <Spinner variant="ring" className="block shrink-0 text-[color:var(--status-working)]"
      style={{ width: size + 2, height: size + 2 }} {...named} />
  ) : (
    <span className="block shrink-0 rounded-full" style={{ width: size, height: size, background: COLOR[state] }} {...named} />
  );
}
