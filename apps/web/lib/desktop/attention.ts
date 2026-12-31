// Keep-awake and the taskbar, renderer side.
//
// Reports to the desktop shell whether any session is running and how many
// chats wait for the user, the number the sidebar's bell shows, and opens the
// session of a clicked notification. The shell holds the system awake
// (desktop/main/windows/attention-service.js). What the user is notified of is
// decided by the Worker (openprogram/interfaces/server/owner_notices.py), which
// hears from this page only what it shows (net/ws/shown-conversations.ts).
// Outside the desktop shell every call is a no-op.
import { desktopBridge } from "@/lib/desktop/bridge/bridge-api";
import { hasLocalOpenProgramWork } from "@/lib/chat/run/local-running";
import { useOtherBranchRuns } from "@/lib/chat/run/other-branch-runs";
import { useSessionStore } from "@/lib/session-store";
import { conversationTotals } from "@/lib/session-store/conversation-views";

/**
 * Report whether any session in this window's store is running and how many
 * chats wait for the user, and open
 * the session a clicked notification names. Returns the cleanup.
 */
export function startAttentionBridge(openSession: (sessionId: string) => void): () => void {
  const attention = desktopBridge()?.attention;
  if (!attention) return () => {};
  // Only local OpenProgram work counts as busy; synced external-app sessions
  // (Claude, Codex, Antigravity, Cursor, Hermes) and remote machines run in
  // independent processes and must not block local updates or keep-awake.
  let busy = hasLocalOpenProgramWork();
  attention.reportBusy(busy);
  const syncBusy = () => {
    const next = hasLocalOpenProgramWork();
    if (next === busy) return;
    busy = next;
    attention.reportBusy(busy);
  };
  let waiting = 0;
  const syncWaiting = () => {
    const next = conversationTotals(useSessionStore.getState().conversations).attention.size;
    if (next === waiting) return;
    waiting = next;
    attention.reportWaiting?.(waiting);
  };
  syncWaiting();
  const unsubscribeStore = useSessionStore.subscribe(() => {
    syncBusy();
    syncWaiting();
  });
  const unsubscribeBranches = useOtherBranchRuns.subscribe(syncBusy);
  const unsubscribeOpen = attention.onOpenSession((sessionId) => {
    if (typeof sessionId === "string" && sessionId) openSession(sessionId);
  });
  return () => {
    unsubscribeStore();
    unsubscribeBranches();
    unsubscribeOpen();
    attention.reportBusy(false);
    attention.reportWaiting?.(0);
  };
}
