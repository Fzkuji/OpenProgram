/**
 * A private chat ends when its tab is closed: the server deletes the
 * conversation with its files.
 *
 * Each window looks after the private chats its own tabs held. One whose tab
 * moved to another window is still open there. What no window ends (the
 * browser was closed, the connection never came back) the server ends itself
 * (openprogram/interfaces/server/server_runtime/private_chats.py).
 */
import { isPrivateChat, setPrivateChat, subscribePrivateChats } from "@/lib/chat/private-chats";
import { wsRequest } from "@/lib/net/ws/ws-request";
import { useSessionStore } from "@/lib/session-store";
import { centerTabsStorageKey } from "@/lib/tabs/center-tabs-persistence";
import { useCenterTabs, type CenterTab } from "@/lib/tabs/center-tabs-store";
import { sessionHistory } from "@/lib/tabs/navigation/session-history";

/** A tab dragged to another window is in neither for a moment. */
const MOVE_MS = 5000;

/** Every conversation the tabs show or can go back to. */
export function sessionsOfTabs(tabs: readonly CenterTab[]): Set<string> {
  const ids = new Set<string>();
  for (const tab of tabs) {
    for (const page of [tab, ...(tab.pageHistory?.entries ?? [])]) {
      if (page.kind !== "session") continue;
      if (page.sessionId) ids.add(page.sessionId);
      for (const entry of sessionHistory(page).entries) if (entry.sessionId) ids.add(entry.sessionId);
    }
  }
  return ids;
}

function openInAnotherWindow(sessionId: string): boolean {
  try {
    const own = centerTabsStorageKey();
    for (let i = 0; i < localStorage.length; i += 1) {
      const key = localStorage.key(i);
      if (key?.startsWith("centerTabs:") && key !== own
        && localStorage.getItem(key)?.includes(JSON.stringify(sessionId))) return true;
    }
  } catch { /* no storage: no other window to ask */ }
  return false;
}

/** Whether the server deleted it. A draft it never had is deleted as well. */
async function end(sessionId: string): Promise<boolean> {
  const reply = await wsRequest<{ session_id: string; status: string }>(
    "delete_session", { session_id: sessionId }, "session_delete_result",
    (data) => data.session_id === sessionId && (data.status === "deleted" || data.status === "failed"),
    20_000, { requestId: true },
  ).catch(() => null);
  return reply?.status === "deleted";
}

/** Ends the private chats whose tab this window closes. Returns its stop. */
export function watchPrivateChats(): () => void {
  const mine = new Set<string>();
  const closing = new Map<string, ReturnType<typeof setTimeout>>();

  const finish = async (id: string) => {
    if (sessionsOfTabs(useCenterTabs.getState().tabs).has(id)) return;
    if (openInAnotherWindow(id)) { mine.delete(id); return; }
    if (useSessionStore.getState().wsStatus !== "open") return;      // on the next connection
    if (!(await end(id))) return;
    mine.delete(id);
    setPrivateChat(id, false);
  };
  const look = () => {
    const open = sessionsOfTabs(useCenterTabs.getState().tabs);
    for (const id of open) if (isPrivateChat(id)) mine.add(id);
    for (const id of mine) {
      if (open.has(id) || !isPrivateChat(id)) {
        clearTimeout(closing.get(id));
        closing.delete(id);
        if (!open.has(id)) mine.delete(id);
      } else if (!closing.has(id)) {
        closing.set(id, setTimeout(() => {
          void finish(id).finally(() => closing.delete(id));
        }, MOVE_MS));
      }
    }
  };
  look();
  const stops = [
    useCenterTabs.subscribe((state, previous) => { if (state.tabs !== previous.tabs) look(); }),
    useSessionStore.subscribe((state, previous) => {
      if (state.wsStatus === "open" && previous.wsStatus !== "open") look();
    }),
    subscribePrivateChats(look),
  ];
  return () => {
    for (const stop of stops) stop();
    for (const timer of closing.values()) clearTimeout(timer);
  };
}
