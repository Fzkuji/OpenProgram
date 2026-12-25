/** Whether a comparison is drawn in columns, or as one line above the reply
 *  of the branch shown. */
import type { ChatMsg, useSessionStore } from "@/lib/session-store";

type Store = Pick<ReturnType<typeof useSessionStore.getState>, "messageOrder" | "rowsByView">;

/** Whether the person has sent something after `messageId`. Read from the end: the rows after it.
 *  The note that continues a reply after a restart is nobody's message. */
export function wentOn(store: Store, viewKey: string, messageId: string): boolean {
  const order = store.messageOrder[viewKey] ?? [];
  const rows = store.rowsByView[viewKey] ?? {};
  for (let at = order.length - 1; at >= 0 && order[at] !== messageId; at -= 1) {
    const row = rows[order[at]];
    if (row?.role === "user" && !row.steering && !row.trigger) return true;
  }
  return false;
}

/** In columns until a reply is taken over or the conversation goes on; what the person chose wins.
 *  `taken` as compare-models.ts `takenOf` tells it. The row of a message that is not the first
 *  column's does not name the columns: it waits until they were read. */
export function comparisonShown(
  store: Store, viewKey: string, msg: ChatMsg, taken: number | null | undefined, chosen: boolean | undefined,
): boolean {
  if (!msg.compare) return false;
  if (chosen !== undefined) return chosen;
  return (taken === null || (taken === undefined && msg.compare.id === msg.id)) && !wentOn(store, viewKey, msg.id);
}
