/** The research (/research) of each conversation, as its load, an HTTP answer
 *  or a `research_update` frame gave it last. */
import { create } from "zustand";

export type ResearchStatus = "planning" | "planned" | "researching" | "writing" | "done" | "stopped" | "cancelled";

export interface ResearchPlan { title: string; questions: string[]; approach: string; revision: number; by?: "agent" | "person" }
export interface ResearchLimits { minutes: number | null; cost_usd: number | null; sources: number | null }
export interface ResearchSource {
  n: number;
  /** Its number in the report, when the report cites it. */
  k?: number;
  address: string;
  title: string;
  kind: "page" | "file" | "excerpt" | "opened";
  read_at?: number;
  length?: number;
}
export interface ResearchVersion {
  version: number; created_at: number; title: string; cited: number; statements: number;
  unsourced_count: number; own_count: number; figures_count: number;
}

export interface Research {
  id: string;
  title: string;
  question: string;
  status: ResearchStatus;
  reason: string;
  /** Why searching ended before the plan was worked through: a limit's name or "person". */
  finish: string;
  /** What the Agent lacks to research: "search", "read" or "both". */
  missing?: string;
  revision: number;
  plan: ResearchPlan | null;
  limits: ResearchLimits;
  spent: { seconds: number; cost_usd: number; cost_known: boolean; tokens: number };
  active_since: number | null;
  search_count: number;
  source_count: number;
  failed_reads: number;
  activity: { kind: "search" | "page" | "file"; text: string; at: number } | null;
  last_sources: ResearchSource[];
  last_searches: string[];
  report: ResearchVersion | null;
  versions: ResearchVersion[];
  created_at?: number;
  updated_at: number;
  /** The branch of the conversation it belongs to. */
  branch_id?: string | null;
  deleted?: boolean;
}

export const useResearch = create<{ bySession: Record<string, Research | null> }>(() => ({ bySession: {} }));

export function useSessionResearch(sessionId: string | null): Research | null {
  return useResearch((state) => (sessionId && state.bySession[sessionId]) || null);
}

/** Answers can arrive out of order: an older state of one research never replaces a newer one. */
export function updateSessionResearch(sessionId: string, research: Research | null): void {
  const before = useResearch.getState().bySession[sessionId];
  if (research && before?.id === research.id && before.revision > research.revision) return;
  useResearch.setState(({ bySession }) => ({ bySession: { ...bySession, [sessionId]: research?.deleted ? null : research } }));
}

/** A change of one research, while the store holds the one the conversation is at: an earlier research that is
 *  looked at or deleted on its page does not take its place. */
export function noteResearch(sessionId: string, research: Research): void {
  const shown = useResearch.getState().bySession[sessionId];
  if (shown && shown.id !== research.id && (research.deleted || (shown.created_at ?? 0) > (research.created_at ?? 0))) return;
  updateSessionResearch(sessionId, research);
}

export function forgetSessionResearch(sessionId: string): void {
  useResearch.setState(({ bySession }) => {
    if (!(sessionId in bySession)) return { bySession };
    const { [sessionId]: _gone, ...rest } = bySession;
    return { bySession: rest };
  });
}

export const reportPath = (sessionId: string, id: string) =>
  `/research?session=${encodeURIComponent(sessionId)}&id=${encodeURIComponent(id)}`;

