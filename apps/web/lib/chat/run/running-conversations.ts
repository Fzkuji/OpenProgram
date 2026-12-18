"use client";

import { useSyncExternalStore } from "react";
import { useSessionStore } from "@/lib/session-store";
import { useAppActivity } from "./app-activity";
import { sessionsWithBranchRun, useOtherBranchRuns } from "./other-branch-runs";

/** The conversations something runs in. A turn on a branch other than the
 *  selected one (a Goal that follows its own branch, a message sent to
 *  another branch) counts, and so does one being answered in its own app
 *  (the Claude app, Codex). The same set until one starts or ends. */
export function runningConversations(): ReadonlySet<string> {
  const { runningTasks } = useSessionStore.getState();
  const { runs } = useOtherBranchRuns.getState();
  const { bySession } = useAppActivity.getState();
  if (runningTasks === read.runningTasks && runs === read.runs && bySession === read.bySession) return read.running;
  const now = new Set([runningTasks, sessionsWithBranchRun(runs), bySession].flatMap((found: Record<string, unknown>) =>
    Object.keys(found).filter((id) => found[id])));
  const same = now.size === read.running.size && [...now].every((id) => read.running.has(id));
  read = { runningTasks, runs, bySession, running: same ? read.running : now };
  return read.running;
}

let read: { runningTasks?: object; runs?: object; bySession?: object; running: ReadonlySet<string> } = { running: new Set() };

/** Calls `listener` when one may have started or ended. */
export function subscribeRunningConversations(listener: () => void): () => void {
  const off = [useSessionStore, useOtherBranchRuns, useAppActivity].map((store) => store.subscribe(listener));
  return () => { for (const stop of off) stop(); };
}

export function useRunningConversations(): ReadonlySet<string> {
  return useSyncExternalStore(subscribeRunningConversations, runningConversations, runningConversations);
}
