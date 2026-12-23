import { followShownChannel } from "@/lib/channels/channel-health";
import { useSessionStore } from "@/lib/session-store";

/** Reserve or release the running slot of the conversation shown, from which
 *  its composer draws Send or Stop. */
export function setRunning(running: boolean): void {
  const sid = useSessionStore.getState().currentSessionId || "";
  if (!sid) return;
  const store = useSessionStore.getState();
  // A slot that names its turn stays: without the execution's id the Stop
  // button could not send its command.
  if (!running) store.setRunningTaskFor(sid, null);
  else if (!store.runningTasks[sid]) store.setRunningTaskFor(sid, { session_id: sid, msg_id: "" });
}

// `data-run-active` on #chatMessages drives CSS greying-out of
// Edit/Retry while a run is in flight.
export function setRunActive(active: boolean): void {
  if (typeof document === "undefined") return;
  const c = document.getElementById("chatMessages");
  if (c) c.setAttribute("data-run-active", active ? "true" : "false");
}

// The flag is one DOM attribute for whichever chat the shell shows: it
// follows that chat's running task, so switching chats never carries the
// previous chat's run over. Explicit setRunActive calls (a retry before its
// running_task arrives) hold until the shown chat or its task changes.
let runActiveShown: { key: string | null; running: boolean } | null = null;
useSessionStore.subscribe((s) => {
  const key = s.activeChatKey ?? s.currentSessionId ?? null;
  const running = Boolean(key && s.runningTasks[key]);
  if (runActiveShown?.key === key && runActiveShown.running === running) return;
  runActiveShown = { key, running };
  setRunActive(running);
  followShownChannel();
});
