/** The Goal of each conversation, as its load, an HTTP answer or a
 *  `goal_update` frame gave it last. */
import { create } from "zustand";
import { selectRow, useSessionStore } from "@/lib/session-store";
import type { GoalVerification } from "./decisions/goal-verification";

export interface GoalState {
  end_records?: { anchor_id: string | null; goal: GoalState }[];
  execution_mode?: string;
  schema_version?: number;
  verification_message?: { message_id: string; presentation: GoalVerification } | null;
  goal_id?: string;
  run_id?: string;
  execution_id?: string;
  stop_requested?: boolean;
  revision?: number;
  version?: number;
  text?: string;
  status?: string;
  phase?: string;
  budget?: {
    max_tokens?: number | null;
    max_elapsed_s?: number | null;
    max_cost_usd?: number | null;
  };
  usage?: {
    accounting_pending?: boolean;
    tokens_known?: boolean;
    total_tokens?: number;
    cost_usd?: number;
    cost_known?: boolean;
    unknown_token_requests?: number;
    unknown_cost_requests?: number;
    active_elapsed_s?: number;
    active_time_known?: boolean;
  };
  checklist?: { text: string; done: boolean }[] | null;
  /** The Goal's latest task: its current step and counted steps. Dropped
   *  steps are not in the total; absent while the Goal has no steps. */
  progress?: {
    task?: string;
    title?: string;
    step?: string | null;
    /** The place of the step in progress among the counted steps. */
    on?: number | null;
    done?: number;
    total?: number;
    anchor?: string;
  } | null;
  last_reason?: string;
  recoverable?: boolean;
  pause_reason?: string;
  /** A persistent Goal's wall-clock end (epoch seconds); rests count toward it. */
  deadline_at?: number | null;
  persistent?: boolean;
  /** The rest the Goal is taking (phase `resting`): no turn runs until `until`; with
   *  `verify`, until the conversation's other work has ended, whose end is not known. */
  rest?: { since?: number; until?: number; reason?: string; verify?: boolean } | null;
}

export const useSessionGoals = create<{ goals: Record<string, GoalState | null> }>(() => ({ goals: {} }));

export function useSessionGoal(sessionId: string | null): GoalState | null {
  return useSessionGoals((state) => (sessionId && state.goals[sessionId]) || null);
}

/** Answers can arrive out of order; an older version never replaces a newer one. */
export function updateSessionGoal(sessionId: string, goal: GoalState | null): void {
  const previous = useSessionGoals.getState().goals[sessionId];
  if ((previous?.version ?? 0) > (goal?.version ?? 0)) return;
  useSessionGoals.setState(({ goals }) => ({ goals: { ...goals, [sessionId]: goal } }));
  const result = goal?.verification_message;
  if (result && selectRow(sessionId, result.message_id)(useSessionStore.getState())) {
    useSessionStore.getState().applyLocalChange(sessionId, {
      kind: "overlay_set", rowId: result.message_id,
      fields: { goalVerification: result.presentation }, clear: ["until_field_matches"],
    });
  }
}

export function forgetSessionGoal(sessionId: string): void {
  useSessionGoals.setState(({ goals }) => {
    if (!(sessionId in goals)) return { goals };
    const { [sessionId]: _gone, ...rest } = goals;
    return { goals: rest };
  });
}
