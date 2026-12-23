/** The conversation the chat shell has opened. The route effect
 *  (`page-shell.tsx`) opens the one its URL names unless it is this one, so
 *  whoever makes a conversation current and opens it by another way says so
 *  here. One made current ahead of its route (`preload-session.ts`) is not
 *  opened yet: the route still reads it. */
let opened: string | null = typeof window === "undefined"
  ? null : window.location?.pathname?.match(/^\/s\/([^/]+)/)?.[1] ?? null;

export function openedConversation(): string | null {
  return opened;
}

export function noteOpened(sessionId: string | null): void {
  opened = sessionId;
}
