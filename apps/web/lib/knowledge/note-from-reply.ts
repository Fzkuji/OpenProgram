/** "Add to a collection" of a reply: the text the dialog opens with (components/knowledge/reply-note-dialog.tsx). */
import { create } from "zustand";

export const useReplyNote = create<{ text: string | null }>(() => ({ text: null }));
export const openReplyNote = (text: string): void => useReplyNote.setState({ text });
export const closeReplyNote = (): void => useReplyNote.setState({ text: null });
