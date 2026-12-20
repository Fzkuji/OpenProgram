import { useMemo, useSyncExternalStore } from "react";
import { useSessionStore } from "@/lib/session-store";
import { conversationTotals } from "@/lib/session-store/conversation-views";
import { runningConversations, subscribeRunningConversations } from "@/lib/chat/run/running-conversations";
import { LOCAL_ID, machineOnline, type MachineInfo } from "@/lib/machines/store";

export interface MachineLoad { running: number; attention: number }
const NONE: MachineLoad = { running: 0, attention: 0 };

/** How many conversations run on each computer and how many there need the
 *  user; one that waits for an answer is only among the second. It walks only those, and changes only when a figure does. */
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
  const count = (id: string, what: keyof MachineLoad) => {
    const row = conversations[id];
    if (!row || row.archived || (what === "running" && row.status === "needs_input")) return;
    const machine = row.machine_id || LOCAL_ID;
    (loads[machine] ??= { running: 0, attention: 0 })[what] += 1;
  };
  for (const id of runningConversations()) count(id, "running");
  for (const id of conversationTotals(conversations).attention) count(id, "attention");
  return JSON.stringify(loads);
}

/** The chats with a result not looked at, that neither run nor need the user. */
export function freshResults(): string[] {
  const { unread, attention } = conversationTotals(useSessionStore.getState().conversations);
  const running = runningConversations();
  return [...unread].filter((id) => !attention.has(id) && !running.has(id));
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
  const { conversations } = useSessionStore.getState();
  return [...runningConversations()].filter((id) => {
    const row = conversations[id];
    return row && !row.archived && row.status !== "needs_input";
  }).length;
}

/** A configured computer that is known not to answer; one still being tried is not. */
export function machineAway(machine: MachineInfo | null | undefined): boolean {
  return !machineOnline(machine ?? null) && machine?.status?.state !== "connecting";
}
