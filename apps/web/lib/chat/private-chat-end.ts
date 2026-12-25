/**
 * A private chat ends when its tab is closed: the server deletes the
 * conversation with its files.
 *
 * Each window looks after the private chats its own tabs held, and tells the
 * server which ones it has open: again on every connection, so that a chat
 * goes on after the server restarted, and before it asks to end one, which
 * the server refuses while another window or browser has it open. What no
 * window ends (the browser was closed, the connection never came back) the
 * server ends itself
 * (openprogram/interfaces/server/server_runtime/private_chats.py).
 */
import { isPrivateChat, setPrivateChat, subscribePrivateChats } from "@/lib/chat/private-chats";
import { forgetComparisons } from "@/lib/chat/compare/compare-state";
import { forgetSideQuestions } from "@/lib/chat/side-question-state";
import { getSocket } from "@/lib/net/ws/socket";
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

/** The private conversations of these tabs that have a message, newest tab first. */
export function openPrivateChats(tabs: readonly CenterTab[], ids: ReadonlySet<string>): string[] {
  const open = tabs.flatMap((tab) => (tab.kind === "session" && tab.sessionId && !tab.draft && ids.has(tab.sessionId) ? [tab.sessionId] : []));
  return [...new Set(open)].reverse();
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

/** `deleted`, `open` while another window shows it, or null when it is to be
 *  tried again. A draft the server never had is deleted as well. */
async function end(sessionId: string): Promise<"deleted" | "open" | null> {
  const reply = await wsRequest<{ session_id: string; status: string }>(
    "delete_session", { session_id: sessionId, unless_open: true }, "session_delete_result",
    (data) => data.session_id === sessionId && ["deleted", "open", "failed"].includes(data.status),
    20_000, { requestId: true },
  ).catch(() => null);
  return reply?.status === "deleted" || reply?.status === "open" ? reply.status : null;
}

/** Tells the server which private chats this window has open; false without a connection. */
function say(ids: readonly string[]): boolean {
  const socket = getSocket();
  if (!socket || socket.readyState !== WebSocket.OPEN) return false;
  socket.send(JSON.stringify({ action: "private_chats_open", session_ids: ids }));
  return true;
}

/** Ends the private chats whose tab this window closes. Returns its stop. */
export function watchPrivateChats(): () => void {
  const mine = new Set<string>();
  const closing = new Map<string, ReturnType<typeof setTimeout>>();
  /** What the server was told last on this connection; "" is no private chat. */
  let said = "";

  const finish = async (id: string) => {
    if (sessionsOfTabs(useCenterTabs.getState().tabs).has(id)) return;
    if (openInAnotherWindow(id)) { mine.delete(id); return; }
    if (useSessionStore.getState().wsStatus !== "open") return;      // on the next connection
    const ended = await end(id);
    if (!ended) return;
    mine.delete(id);
    forgetSideQuestions(id);
    forgetComparisons(id);
    if (ended === "deleted") setPrivateChat(id, false);
  };
  const look = () => {
    const open = sessionsOfTabs(useCenterTabs.getState().tabs);
    const shown = [...open].filter(isPrivateChat).sort();
    for (const id of shown) mine.add(id);
    if (shown.join() !== said && say(shown)) said = shown.join();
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
      if (state.wsStatus === "open" && previous.wsStatus !== "open") {
        said = "";
        look();
      }
    }),
    subscribePrivateChats(look),
  ];
  return () => {
    for (const stop of stops) stop();
    for (const timer of closing.values()) clearTimeout(timer);
  };
}
