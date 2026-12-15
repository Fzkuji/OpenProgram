"use client";

import {
  sessionResourceView,
  useBrowserResourceStore,
} from "./session-resources";

/** Subscribe to the window-level resource projection. Does not own ingestion. */
export function useSessionResources(sessionId: string | null) {
  const rows = useBrowserResourceStore(s => s.rows);
  const snapshotComplete = useBrowserResourceStore(s => s.snapshotComplete);
  const snapshotFailed = useBrowserResourceStore(s => s.snapshotFailed);
  const connected = useBrowserResourceStore(s => s.connected);
  const viewedBranch = useBrowserResourceStore(s => s.viewedBranch);
  // The view is built from the subscribed values, not read from the store
  // again: the React Compiler caches a call whose inputs did not change.
  return {
    ...sessionResourceView(sessionId, { rows, snapshotComplete, snapshotFailed, connected, viewedBranch }),
    currentBranchName: null as string | null,
  };
}
