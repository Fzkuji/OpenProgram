import { useMemo, useSyncExternalStore } from "react";
import { useSessionStore } from "@/lib/session-store";
import { conversationState, needsUser, type ConversationState } from "@/lib/session-store/conversation-state";
import { conversationTotals } from "@/lib/session-store/conversation-views";
import { runningConversations, subscribeRunningConversations } from "@/lib/chat/run/running-conversations";
import { LOCAL_ID, machineOnline, type MachineInfo } from "@/lib/machines/store";

export interface MachineLoad { running: number; attention: number }
const NONE: MachineLoad = { running: 0, attention: 0 };

/** The state of a conversation of the list, by its id. */
function stateOf(id: string): ConversationState {
  const row = useSessionStore.getState().conversations[id];
  return row ? conversationState(row, runningConversations().has(id)) : "idle";
}

/** How many conversations run on each computer and how many there need the
 *  user, each in one of the two. It walks only those, and changes only when a figure does. */
export function useMachineLoad(): (machineId: string) => MachineLoad {
  const figures = useSyncExternalStore(subscribeRunningConversations, loadFigures, loadFigures);
  return useMemo(() => {
    const loads = JSON.parse(figures) as Record<string, MachineLoad>;
    return (machineId) => loads[machineId] ?? NONE;
  }, [figures]);
}

function loadFigures(): string {
  const { conversations } = useSessionStore.getState();
  const loads: Record<string, MachineLoad> = {};
  for (const id of new Set([...runningConversations(), ...conversationTotals(conversations).attention])) {
    const state = stateOf(id);
    if (state === "idle") continue;
    const load = loads[conversations[id].machine_id || LOCAL_ID] ??= { running: 0, attention: 0 };
    load[needsUser(state) ? "attention" : "running"] += 1;
  }
  return JSON.stringify(loads);
}

/** The chats with a result not looked at, that neither run nor need the user. */
export function freshResults(): string[] {
  return [...conversationTotals(useSessionStore.getState().conversations).unread].filter((id) => stateOf(id) === "unread");
}

const freshCount = () => freshResults().length;
const subscribeBoth = (listener: () => void) => {
  const off = [useSessionStore.subscribe(listener), subscribeRunningConversations(listener)];
  return () => { for (const stop of off) stop(); };
};
export const useFreshCount = (): number => useSyncExternalStore(subscribeBoth, freshCount, freshCount);

/** How many run on all of them, counted the same way. */
export function useRunningCount(): number {
  return useSyncExternalStore(subscribeRunningConversations, runningCount, runningCount);
}

function runningCount(): number {
  return [...runningConversations()].filter((id) => stateOf(id) === "working").length;
}

/** A configured computer that is known not to answer; one still being tried is not. */
export function machineAway(machine: MachineInfo | null | undefined): boolean {
  return !machineOnline(machine ?? null) && machine?.status?.state !== "connecting";
}
