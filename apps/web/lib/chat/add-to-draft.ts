import { COMPOSER_NEW_KEY, useSessionStore } from "@/lib/session-store";

/** Adds a block below what is typed in the chat's composer, which stays;
 *  blanks alone are replaced.
 *  Without a chat it is the composer of the new conversation. */
export function addToDraft(chatKey: string | null, block: string): void {
  const store = useSessionStore.getState();
  const draft = store.composerDrafts[chatKey ?? COMPOSER_NEW_KEY] || "";
  store.setComposerInputFor(chatKey, draft.trim() ? `${draft}\n\n${block}` : block);
}
