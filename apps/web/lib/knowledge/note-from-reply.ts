/** "Add to a collection" of a reply: the text the dialog opens with (components/knowledge/reply-note-dialog.tsx).
 *  A note whose page closed while it was edited comes here too, with its `title`. */
import { create } from "zustand";

export const useReplyNote = create<{ text: string | null; title?: string }>(() => ({ text: null }));
export const openReplyNote = (text: string): void => useReplyNote.setState({ text, title: undefined });
export const keepUnsavedNote = (title: string, text: string): void => useReplyNote.setState({ text, title });
export const closeReplyNote = (): void => useReplyNote.setState({ text: null, title: undefined });
