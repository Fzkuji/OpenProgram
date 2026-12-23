import { updateSessionGoal, type GoalState } from "@/lib/chat/goal-state";
import type { FrameHandlers } from "./frame";

export const goalFrames: FrameHandlers = {
  goal_update: ({ data }) => {
    const { session_id: sessionId, goal } = (data ?? {}) as { session_id?: string; goal?: GoalState | null };
    if (sessionId) updateSessionGoal(sessionId, goal ?? null);
  },
};
