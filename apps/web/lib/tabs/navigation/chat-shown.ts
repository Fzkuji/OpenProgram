/** Whether the page the window shows is the chat. The chat stays mounted
 *  behind the other pages, so what is in it asks here; it is told once as the
 *  page changes, not for every address (components/app-core.tsx). */
import { create } from "zustand";

export function isChatRoute(pathname: string): boolean {
  return pathname === "/chat" || pathname.startsWith("/s/");
}

export const useChatShown = create<{ shown: boolean }>(() => ({
  shown: typeof window === "undefined" || isChatRoute(window.location.pathname),
}));
