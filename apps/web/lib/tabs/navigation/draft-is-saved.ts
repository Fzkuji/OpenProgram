import { noteOpened } from "@/lib/runtime-bridge/session/opened-conversation";
import { requestSessionLoad } from "@/lib/runtime-bridge/session/session-load";
import { useSessionStore } from "@/lib/session-store";
import { chatAckIsActive, isDraftSession, useCenterTabs } from "@/lib/tabs/center-tabs-store";

/** The server holds the conversation of a draft, though its tab saw no acknowledgement: it is no draft any more, and the
 *  one on screen is read where it stands. False where no tab holds that draft. */
export function draftIsSaved(sessionId: string): boolean {
  if (!isDraftSession(sessionId)) return false;
  const shown = chatAckIsActive(sessionId);
  useCenterTabs.getState().markSessionReady(sessionId);
  if (!shown) return true;
  noteOpened(sessionId);
  useSessionStore.getState().setCurrentConv(sessionId);
  if (window.location.pathname === "/chat") history.replaceState(null, "", "/s/" + sessionId);
  requestSessionLoad({ action: "load_session", session_id: sessionId });
  return true;
}
