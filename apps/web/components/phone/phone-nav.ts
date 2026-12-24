/**
 * Where the phone app is (components/phone/phone-app.tsx). The phone is a
 * stack of pages, as a phone app is: Projects at /chats, a project's
 * chats at /chats?project=<id>, a conversation at /s/<id> (a new one at /chat), its details at
 * /s/<id>?details and a page of the details at /s/<id>?details=<page>;
 * every other route is a page pushed over the list with a Back button.
 * Each step is a history entry, which Framework7's View follows
 * (phone-router.ts): its Back and its swipe from the left edge both go
 * one page back.
 */

import { openSession } from "@/lib/tabs/navigation/open-session";

/** `step`: one step of the transcript a tap opened, which the desktop
 *  shows in the right panel's Details. */
export type DetailsPage = "changes" | "pulls" | "files" | "commands" | "activity" | "resources" | "step";

export function pushUrl(url: string): void {
  if (window.location.pathname + window.location.search === url) return;
  window.history.pushState(null, "", url);
}

export function openDetails(sessionId: string, page?: DetailsPage): void {
  pushUrl(`/s/${encodeURIComponent(sessionId)}?details${page ? `=${page}` : ""}`);
}

export { goBack } from "./phone-router";

/**
 * Open a conversation. Its page is pushed at once and slides in when its
 * messages have drawn (phone-router.ts whenDrawn), so the read of a chat
 * the phone does not hold yet and the page's first draw share one wait,
 * and the page never slides in as an empty New chat.
 */
export function openSessionWhenReady(sessionId: string): void {
  openSession(sessionId);
}
