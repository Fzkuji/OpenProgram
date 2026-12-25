/** Which small window has a conversation (desktop App; small-window.ts), and showing it there. */
import { useCenterTabs, type CenterTab } from "@/lib/tabs/center-tabs-store";
import { desktopBridge } from "./bridge/bridge-api";
import { SMALL_WINDOW } from "./small-window";

/** The small windows whose saved tabs hold the conversation. Main ignores one that is not open. */
export function smallWindowsWith(sessionId: string): string[] {
  const found: string[] = [];
  try {
    for (let i = 0; i < localStorage.length; i += 1) {
      const key = localStorage.key(i);
      if (!key?.startsWith(`centerTabs:${SMALL_WINDOW}`)) continue;
      const tabs = (JSON.parse(localStorage.getItem(key) ?? "{}") as { tabs?: CenterTab[] }).tabs ?? [];
      if (tabs.some((tab) => tab.kind === "session" && tab.sessionId === sessionId)) found.push(key.slice("centerTabs:".length));
    }
  } catch { /* without the list the conversation opens a second time */ }
  return found;
}

/** Show a conversation a notification or another program names: in the small window that has it, else here. */
export async function showNamedConversation(sessionId: string, openHere: (sessionId: string) => void): Promise<void> {
  const bridge = desktopBridge();
  const here = useCenterTabs.getState().tabs.some((tab) => tab.kind === "session" && tab.sessionId === sessionId);
  if (bridge?.openSmallWindow && !here) {
    const holders = smallWindowsWith(sessionId);
    if (holders.length && await bridge.openSmallWindow(sessionId, holders, true).catch(() => false)) return;
  }
  openHere(sessionId);
}
