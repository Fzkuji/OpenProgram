/**
 * The welcome-screen switch the runtime bridge flips when a chat starts
 * or empties.
 */

import { useSessionStore } from "@/lib/session-store";

/** ``fade``: hiding because the chat sent its first message (see
 *  WelcomeScreen). */
export function setWelcomeVisible(show: boolean, fade = false): void {
  // Pure write-through to the React store — the NEW framework owns the
  // welcome layout end-to-end from here. `<WelcomeScreen />` renders (or
  // unmounts) the `.welcome` node off `welcomeVisible`, and the
  // stylesheet keys off that node's presence: `.chat-area:has(.welcome)`
  // locks scroll and `.chat-messages:has(.welcome)` sets the 90px bottom
  // gap. This bridge deliberately touches NO DOM now: the old imperative
  // writes (inline `padding-bottom:150px`, the `.welcome-visible` class)
  // fought the stylesheet and only cleared on hide, which floated the
  // example row ~60px up and kept it there until a reload.
  useSessionStore.getState().setWelcomeVisible(!!show, fade);
}
