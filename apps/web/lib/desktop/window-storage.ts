/**
 * What the pages keep for a window of the desktop App stays after the window
 * closed, so that reopening it brings its tabs and drafts back. The App says
 * which windows are open or can come back; the main window's page removes what
 * is kept for any other, once each time it is loaded.
 */
import type { DesktopBridge } from "./bridge/bridge-api";
import { sessionDraftStorageKey } from "@/lib/chat/send/session-draft-persistence";
import { removeLocal } from "@/lib/storage/local-storage";
import { centerTabsStorageKey } from "@/lib/tabs/center-tabs-persistence";
import { readTransferJournal, transferJournalStorageKey } from "@/lib/tabs/transfer/tab-transfer-journal";

export async function forgetLostWindows(bridge: DesktopBridge): Promise<void> {
  if (bridge.windowId !== "main" || !bridge.knownWindows) return;
  // Listed before asking: a window made meanwhile is not among them.
  const base = centerTabsStorageKey("window-").slice(0, -"window-".length);
  const kept = Array.from({ length: localStorage.length }, (_, i) => localStorage.key(i) ?? "")
    .flatMap((key) => (key.startsWith(`${base}window-`) ? [key.slice(base.length)] : []));
  if (!kept.length) return;
  const known = await bridge.knownWindows().catch(() => null);
  if (!known) return;
  for (const id of kept) {
    // An unfinished move still reads what its window kept.
    if (known.includes(id) || Object.keys(readTransferJournal(id).entries).length) continue;
    for (const key of [centerTabsStorageKey(id), sessionDraftStorageKey(id), transferJournalStorageKey(id)]) {
      removeLocal(key);
    }
  }
}
