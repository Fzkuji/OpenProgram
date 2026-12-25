/**
 * Which unsent chats a link prepared, for the notice above their message box
 * (components/chat/composer/state/link-notice.tsx). Kept with the page's
 * storage, as the draft itself is, so it is still there after a restart. It
 * ends when the message is sent, the chat is closed or the notice is dismissed.
 */
import { create } from "zustand";
import { writeLocal } from "@/lib/storage/local-storage";

export interface LinkNotice {
  /** The project or model the link named that is not here. */
  noProject?: string;
  noModel?: string;
  /** What it named that could not be looked up or set, since the Worker did not answer. */
  unset?: string[];
}

const KEY = "openprogram.linkedDrafts";
const MAX = 20;

function read(): Record<string, LinkNotice> {
  try {
    const stored: unknown = JSON.parse(localStorage.getItem(KEY) ?? "{}");
    return stored && typeof stored === "object" && !Array.isArray(stored) ? stored as Record<string, LinkNotice> : {};
  } catch {
    return {};
  }
}

export const useLinkNotices = create<{ byChat: Record<string, LinkNotice> }>(() => ({
  byChat: typeof window === "undefined" ? {} : read(),
}));

// A chat moved to another window takes its notice along.
if (typeof window !== "undefined") {
  window.addEventListener?.("storage", (event) => {
    if (event.key === KEY || event.key === null) useLinkNotices.setState({ byChat: read() });
  });
}

function write(chat: string, notice: LinkNotice | null): void {
  // Another window can have written meanwhile.
  const { [chat]: _old, ...others } = read();
  const byChat = Object.fromEntries([...Object.entries(others), ...(notice ? [[chat, notice] as const] : [])].slice(-MAX));
  useLinkNotices.setState({ byChat });
  writeLocal(KEY, JSON.stringify(byChat)); // Not stored, it lasts as long as the page.
}

export const setLinkNotice = (chat: string, notice: LinkNotice): void => write(chat, notice);

export function clearLinkNotice(chat: string): void {
  if (useLinkNotices.getState().byChat[chat]) write(chat, null);
}
