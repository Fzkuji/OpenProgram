/** The conversations this window shows. The Worker sends the text and the
 *  thinking of these only; states, questions, list rows and numbered updates
 *  come for every conversation.
 *
 *  They ride as `shown` on frames the page sends anyway: `showing()` adds the
 *  field when it differs from what the socket was last told. A frame of its
 *  own goes out when a running conversation comes on screen, at once, and
 *  otherwise when no other frame has told the change for a while. What is
 *  told late costs a read and never text: the Worker says `transcript_gap`
 *  for a conversation that had text before it was named. */
import { getSocket } from "@/lib/net/ws/socket";
import { useSessionStore } from "@/lib/session-store";

const SETTLE_MS = 1000;
/** Conversations drawn beside the current one, by how many places draw them. */
const beside = new Map<string, number>();
const told = new WeakMap<WebSocket, string>();
let settling: ReturnType<typeof setTimeout> | undefined;

function shownNow(): string[] {
  const { currentSessionId, transcriptReadStatus } = useSessionStore.getState();
  const ids = new Set(beside.keys());
  if (currentSessionId) ids.add(currentSessionId);
  // What is being read is about to be shown, and its text joins the read.
  for (const id in transcriptReadStatus) if (transcriptReadStatus[id] === "loading") ids.add(id);
  return [...ids].sort();
}

/** `frame` for `socket`, saying what this window shows if that has changed. */
export function showing<T extends object>(socket: WebSocket, frame: T): T & { shown?: string[] } {
  const shown = shownNow();
  const key = JSON.stringify(shown);
  if (told.get(socket) === key) return frame;
  told.set(socket, key);
  return { ...frame, shown };
}

function tell(): void {
  clearTimeout(settling);
  settling = undefined;
  const socket = getSocket();
  if (socket?.readyState !== WebSocket.OPEN) return;
  const frame = showing(socket, { action: "set_window_hidden", hidden: document.visibilityState === "hidden" });
  if ("shown" in frame) socket.send(JSON.stringify(frame));
}

function changed(): void {
  const socket = getSocket();
  // The first frame of a connection says what is shown then.
  const before = socket && told.get(socket);
  if (before === undefined) return;
  const shown = shownNow();
  if (JSON.stringify(shown) === before) return;
  const known = new Set<string>(JSON.parse(before));
  const { runningTasks } = useSessionStore.getState();
  if (shown.some((id) => !known.has(id) && runningTasks[id])) tell();
  else settling ??= setTimeout(tell, SETTLE_MS);
}

/** A place beside the current conversation draws this one until the returned call. */
export function showConversation(sessionId: string): () => void {
  beside.set(sessionId, (beside.get(sessionId) ?? 0) + 1);
  changed();
  let drawn = true;
  return () => {
    if (!drawn) return;
    drawn = false;
    const left = beside.get(sessionId)! - 1;
    if (left) beside.set(sessionId, left);
    else beside.delete(sessionId);
    changed();
  };
}

useSessionStore.subscribe((state, previous) => {
  if (state.currentSessionId !== previous.currentSessionId
    || state.transcriptReadStatus !== previous.transcriptReadStatus
    || state.runningTasks !== previous.runningTasks) changed();
});
