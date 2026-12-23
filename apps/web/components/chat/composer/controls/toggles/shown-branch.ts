import { useSessionStore } from "@/lib/session-store";

/** Whether the page still shows `branchId` of this conversation and knows its
 *  settings. A switch changes the store before any component draws it, so an
 *  answer or a click for the branch left is recognized here. */
export function showsBranch(sessionId: string, branchId: string | null): boolean {
  const settings = useSessionStore.getState?.().composerSettingsBySession?.[sessionId];
  return !settings || (!settings.branchSettingsPending && (settings.active_branch_id ?? null) === branchId);
}
