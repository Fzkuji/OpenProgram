// Show or start reading a conversation the moment the user picks it.
//
// Opening a conversation moves the URL with pushState; Next applies that as a
// transition, and the conversation became current only in the route effects
// after it committed (app-shell.tsx sets it, page-shell.tsx reads it), about
// 420 ms after the click. On the click itself:
//   * a conversation this client already holds becomes current at once, so
//     its rows draw on the next frame; the route effect still asks for a
//     fresh copy behind them;
//   * any other is asked for now, so its read is on the wire that much
//     earlier. The route effect's own request folds into this one
//     (session-load keeps one read in flight per session).
import { holdsHistoryWindow, useSessionHistory } from "@/lib/chat/history/session-history";
import { LOCAL_ID } from "@/lib/machines/store";
import { endReadAhead, noteReadAhead } from "@/lib/runtime-bridge/session/read-ahead";
import { requestSessionLoad } from "@/lib/runtime-bridge/session/session-load";
import { useSessionStore } from "@/lib/session-store";
import { isDraftSession } from "@/lib/tabs/center-tabs-store";

/** Whether this client already holds the conversation's rows and window, so
 *  opening it draws at once (the same test page-shell.tsx makes). */
export function sessionHeld(sessionId: string): boolean {
  return holdsHistoryWindow(useSessionHistory.getState().pages[sessionId])
    && (useSessionStore.getState().messageOrder[sessionId]?.length ?? 0) > 0;
}

/** Make a held conversation current now, or ask for one not held yet.
 *  Nothing happens for the one on screen or a draft with nothing to read. */
export function preloadSession(sessionId: string): void {
  if (!sessionId || isDraftSession(sessionId)) return;
  endReadAhead(sessionId);
  const store = useSessionStore.getState();
  if (store.currentSessionId === sessionId) return;
  if (sessionHeld(sessionId)) {
    store.setCurrentConv(sessionId);
    return;
  }
  requestSessionLoad({ action: "load_session", session_id: sessionId });
}

/** The last conversation pointed at while another was still being read. */
let wanted: string | null = null;
let waiting: (() => void) | null = null;

/** The pointer rests on a conversation of another computer, whose read takes
 *  a trip there: it is read now, so the click draws it. One at a time, and of
 *  those passed over meanwhile only the last. One on this computer is read in
 *  the time a click takes. */
export function readAheadOfOpening(sessionId: string): void {
  if (!sessionId || isDraftSession(sessionId)) return;
  const store = useSessionStore.getState();
  const machine = store.conversations[sessionId]?.machine_id;
  if (!machine || machine === LOCAL_ID) return;
  if (store.currentSessionId === sessionId || sessionHeld(sessionId)) return;
  if (waiting) { wanted = sessionId; return; }
  if (store.transcriptReadStatus[sessionId] === "loading") return;
  noteReadAhead(sessionId);
  if (!requestSessionLoad({ action: "load_session", session_id: sessionId })) return;
  const stop = useSessionStore.subscribe((state) => {
    if (state.transcriptReadStatus[sessionId] === "loading") return;
    stop();
    waiting = null;
    const next = wanted;
    wanted = null;
    if (next && next !== sessionId) readAheadOfOpening(next);
  });
  waiting = stop;
}
