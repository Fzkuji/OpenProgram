/** What a conversation's own read gives beside its rows and its place in the
 *  list: where it stands in the branch graph and where it came from. */
import { create } from "zustand";
import { sameData } from "@/lib/session-store/same-data";

/** Set while the chosen branch is one a sub-agent was given. */
export interface SpawnedBranch {
  root_id?: string;
  caller_id: string;
  caller_head_id?: string | null;
  caller_session_id?: string | null;
  back_target?: string | null;
  first_reply?: string | null;
  label?: string | null;
}

/** A copy's or a fork's source. */
export interface BranchedFrom {
  session_id: string;
  /** Set for a fork from an earlier message; null for a whole copy. */
  msg_id?: string | null;
  /** The source's title when the session was loaded. */
  title?: string | null;
  /** False once the source conversation was deleted. */
  exists?: boolean;
  /** A fork's prompt in the source; null once it is gone. */
  at_msg_id?: string | null;
  /** The start of that prompt's text. */
  msg_preview?: string | null;
}

/** It went on at another computer of the person, or came from one. */
export interface Continued {
  /** `machine_id` is "" where the other computer carried it over: this one cannot fetch it back. */
  on?: { computer: string; machine_id?: string; session_id: string } | null;
  from?: { computer: string; session_id: string } | null;
}

export interface ConversationDetails {
  head_id?: string | null;
  graph?: unknown[];
  context_stats?: Record<string, unknown> | null;
  spawned_branch?: SpawnedBranch | null;
  branched_from?: BranchedFrom | null;
  continued?: Continued | null;
}

const NONE: ConversationDetails = {};

export const useConversationDetails = create<{ details: Record<string, ConversationDetails> }>(() => ({ details: {} }));

export function conversationDetails(sessionId: string | null | undefined): ConversationDetails {
  return (sessionId && useConversationDetails.getState().details[sessionId]) || NONE;
}

/** Fields left out keep what they hold. Where the conversation came from
 *  keeps its identity when a read repeats it, so its banner is not drawn again. */
export function setConversationDetails(sessionId: string, given: ConversationDetails): void {
  const held = conversationDetails(sessionId);
  const same = <T,>(before: T, now: T): T => (now === undefined || sameData(before, now) ? before : now);
  const next: ConversationDetails = {
    head_id: given.head_id === undefined ? held.head_id : given.head_id,
    graph: given.graph ?? held.graph,
    context_stats: given.context_stats === undefined ? held.context_stats : given.context_stats,
    spawned_branch: same(held.spawned_branch, given.spawned_branch),
    branched_from: same(held.branched_from, given.branched_from),
    continued: same(held.continued, given.continued),
  };
  useConversationDetails.setState(({ details }) => ({ details: { ...details, [sessionId]: next } }));
}

export function forgetConversationDetails(sessionId: string): void {
  useConversationDetails.setState(({ details }) => {
    if (!(sessionId in details)) return { details };
    const { [sessionId]: _gone, ...rest } = details;
    return { details: rest };
  });
}
