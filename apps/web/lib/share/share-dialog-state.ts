/** Which conversation or page the Share dialog is open for (components/share/share-dialog.tsx). */
import { create } from "zustand";

/** What a dialog is about: a conversation, up to one message or whole, or an HTML file. */
export type ShareTarget =
  | { kind: "conversation"; sessionId: string; messageId?: string }
  | { kind: "page"; path: string; sessionId?: string; projectId?: string };

export const useShareDialog = create<{ target: ShareTarget | null }>(() => ({ target: null }));
export const openShareDialog = (target: ShareTarget): void => useShareDialog.setState({ target });
export const closeShareDialog = (): void => useShareDialog.setState({ target: null });
