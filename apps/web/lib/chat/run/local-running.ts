"use client";

/**
 * Local OpenProgram worker activity that a local update/restart would interrupt.
 *
 * Synced external-app sessions (`useAppActivity`: Claude Desktop, `claude` CLI,
 * Codex, Antigravity, Cursor, DeepSeek Harness, Hermes) run in their own
 * independent processes outside OpenProgram, and remote-machine conversations
 * (`machine_id` naming another computer) run on that remote worker. Neither is
 * interrupted by restarting this computer's OpenProgram worker or App, so
 * neither should block updates or mark this computer's attention service busy.
 */
import { LOCAL_ID } from "@/lib/machines/machine-form";
import { useSessionStore } from "@/lib/session-store";
import { sessionsWithBranchRun, useOtherBranchRuns } from "@/lib/chat/run/other-branch-runs";

type ConversationsMap = Record<string, { machine_id?: string | null } | undefined>;

/** True unless `sessionId` is known to live on a remote OpenProgram machine. */
export function isLocalConversation(
  sessionId: string,
  conversations?: ConversationsMap,
): boolean {
  const machineId = conversations?.[sessionId]?.machine_id;
  return !machineId || machineId === LOCAL_ID;
}

export function hasLocalRunningTasks(
  runningTasks: Record<string, unknown>,
  conversations?: ConversationsMap,
): boolean {
  return Object.keys(runningTasks).some((id) => isLocalConversation(id, conversations));
}

export function hasLocalBranchRuns(
  runs: Parameters<typeof sessionsWithBranchRun>[0],
  conversations?: ConversationsMap,
): boolean {
  return Object.keys(sessionsWithBranchRun(runs)).some((id) => isLocalConversation(id, conversations));
}

/** Non-hook snapshot check for bridges such as desktop attention / update idle detection. */
export function hasLocalOpenProgramWork(): boolean {
  const { runningTasks, conversations } = useSessionStore.getState();
  if (hasLocalRunningTasks(runningTasks, conversations)) return true;
  return hasLocalBranchRuns(useOtherBranchRuns.getState().runs, conversations);
}

/** React hook: whether this computer's own OpenProgram worker has a running
 *  foreground task or other-branch turn. */
export function useHasLocalOpenProgramWork(): boolean {
  const hasRunningTasks = useSessionStore((s) => hasLocalRunningTasks(s.runningTasks, s.conversations));
  const branchSessionIds = useOtherBranchRuns((s) => {
    const keys = Object.keys(sessionsWithBranchRun(s.runs));
    return keys.length ? keys.join("\0") : "";
  });
  const hasBranchRuns = useSessionStore((s) => {
    if (!branchSessionIds) return false;
    return branchSessionIds.split("\0").some((id) => isLocalConversation(id, s.conversations));
  });
  return hasRunningTasks || hasBranchRuns;
}
