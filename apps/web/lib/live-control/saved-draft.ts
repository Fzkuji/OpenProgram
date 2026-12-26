/**
 * What is said to Live Control in an open New chat is saved under the id of that draft. The window that shows the draft
 * is another one than the floating bar, which hears of it: there the draft becomes the conversation, where it stands.
 * What was said last can be saved after the bar has closed; then the list of conversations names the draft.
 */
import { draftIsSaved } from "@/lib/tabs/navigation/draft-is-saved";
import { useSessionStore } from "@/lib/session-store";

const CHANNEL = "openprogram.live-control.saved-draft";

// The New chats Live Control was started in, in this window.
const followed = new Set<string>();

export function followDraft(sessionId: string): void {
  followed.add(sessionId);
}

/** The server lists this conversation. */
export function draftListed(sessionId: string): void {
  if (followed.has(sessionId)) take(sessionId);
}

function take(sessionId: string): void {
  followed.delete(sessionId);
  // The server has the project of the draft already.
  if (draftIsSaved(sessionId)) useSessionStore.getState().takePendingProject(sessionId);
}

export function tellDraftSaved(sessionId: string): void {
  take(sessionId);
  if (typeof BroadcastChannel === "undefined") return;
  const channel = new BroadcastChannel(CHANNEL);
  channel.postMessage(sessionId);
  channel.close();
}

export function followSavedDrafts(): void {
  if (typeof BroadcastChannel === "undefined") return;
  const channel = new BroadcastChannel(CHANNEL);
  // Node, which runs the tests, would wait for it.
  (channel as { unref?(): void }).unref?.();
  channel.onmessage = ({ data }: MessageEvent<string>) => take(data);
}
