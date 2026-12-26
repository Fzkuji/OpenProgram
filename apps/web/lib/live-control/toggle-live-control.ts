import { useSessionStore } from "@/lib/session-store";
import { isDraftSession } from "@/lib/tabs/center-tabs-store";
import { useLiveControlStore } from "./live-control-store";

/**
 * Start Live Control in the conversation shown, or end it: the composer's menu,
 * the tray's item and the shortcut. A conversation the server has not got yet is
 * not named; a saved one keeps the `local_` id its draft had, so the id does not tell.
 */
export function toggleLiveControl(): void {
  const shown = (useSessionStore.getState().currentSessionId ?? "").trim();
  void useLiveControlStore.getState().toggle(shown && !isDraftSession(shown) ? shown : undefined);
}
