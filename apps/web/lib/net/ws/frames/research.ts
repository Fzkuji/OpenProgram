import { noteResearch, type Research } from "@/lib/research/session-research";
import { useSessionStore } from "@/lib/session-store";
import type { FrameHandlers } from "./frame";

export const researchFrames: FrameHandlers = {
  research_update: ({ data }) => {
    const { session_id: sessionId, research } = (data ?? {}) as { session_id?: string; research?: Research | null };
    if (!sessionId || !research) return;
    // Another branch's research is shown when that branch is: its load brings it.
    const branch = useSessionStore.getState().composerSettingsBySession[sessionId]?.active_branch_id;
    if (branch && research.branch_id && research.branch_id !== branch) return;
    noteResearch(sessionId, research);
  },
};
