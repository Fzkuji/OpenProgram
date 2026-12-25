"use client";

import { Spinner } from "@/components/ui/spinner";
import { useTranslation } from "@/lib/i18n";
import type { ConvSummary } from "@/lib/session-store/types";
import { conversationState, STATE_ORDER, stateWords, type ConversationState } from "@/lib/session-store/conversation-state";

/** The states a mark is drawn for: an idle conversation or group has none. */
export type MarkedState = Exclude<ConversationState, "idle">;

export const STATE_COLOR: Record<Exclude<MarkedState, "working">, string> = {
  needs_input: "var(--status-needs-input)",
  failed: "var(--status-failed)",
  unread: "var(--status-unread)",
};

export interface GroupCounts {
  running: number;
  attention: number;
}

/** The state a group of chats shows in one mark. `marked` is the group's
 *  rows that have any (listView), so the cost does not grow with the group. */
export function groupState(marked: readonly ConvSummary[], running: ReadonlySet<string>): MarkedState | undefined {
  let best = STATE_ORDER.length - 1;
  for (const row of marked) {
    best = Math.min(best, STATE_ORDER.indexOf(conversationState(row, running.has(row.id))));
    if (best === 0) break;
  }
  const state = STATE_ORDER[best];
  return state === "idle" ? undefined : state;
}

/** How many chats in a group run and how many wait for the user, counted
 *  from the group's marked rows in one pass. */
export function groupCounts(marked: readonly ConvSummary[], running: ReadonlySet<string>): GroupCounts {
  let working = 0;
  let attention = 0;
  for (const row of marked) {
    const state = conversationState(row, running.has(row.id));
    if (state === "working") working += 1;
    else if (state === "needs_input") attention += 1;
  }
  return { running: working, attention };
}

/** Trailing figure cluster layout shared by machine, pinned and project headers. */
export const GROUP_FIGURES_CLASS = "flex shrink-0 items-center gap-[8px] text-fs-xs leading-[16px] text-text-muted";

/** One state as a small mark: a turning ring while something runs, else a dot. */
export function StateDot({ state, label, diameter = 8 }: { state: MarkedState; label?: string; diameter?: number }) {
  const named = label ? { role: "img", "aria-label": label, "data-tip": label } : { "aria-hidden": true };
  return state === "working" ? (
    <Spinner variant="ring" className="block shrink-0 text-[color:var(--status-working)]"
      style={{ width: diameter + 2, height: diameter + 2 }} {...named} />
  ) : (
    <span className="block shrink-0 rounded-full" style={{ width: diameter, height: diameter, background: STATE_COLOR[state] }} {...named} />
  );
}

/** The running and needs-you figures shown at the end of a group or project
 *  header: a 7px dot (9px ring) and its count, 4px apart. When neither count
 *  is active, a failed or unread state still shows its lone 7px dot. */
export function GroupFigures({
  attention = 0,
  running = 0,
  state,
  attrPrefix,
}: {
  attention?: number;
  running?: number;
  state?: MarkedState;
  attrPrefix?: "machine" | "project";
}) {
  const { text } = useTranslation();
  const figure = (key: "running" | "attention", value: number, tip: string) => value ? (
    // The name comes first: too narrow for both, the line over the list has the figures.
    <span
      className="flex shrink-0 items-center gap-[4px] @max-[239px]:hidden"
      data-tip={tip}
      {...(attrPrefix ? { [`data-${attrPrefix}-${key}`]: value } : undefined)}
    >
      <StateDot state={key === "running" ? "working" : "needs_input"} diameter={7} />{value}
    </span>
  ) : null;
  if (!attention && !running) {
    return state === "failed" || state === "unread"
      ? <StateDot state={state} diameter={7} label={stateWords(state, text)} />
      : null;
  }
  return (
    <>
      {figure("attention", attention, text(`${attention} need you`, `${attention} 个需要你处理`))}
      {figure("running", running, text(`${running} running`, `${running} 个运行中`))}
    </>
  );
}
