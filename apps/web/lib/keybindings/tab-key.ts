/** Open over the page: Tab goes through what is in it. */
const LAYER = "[role='dialog'], [role='alertdialog'], [role='menu'], [role='listbox']";
const FIELD = "input, textarea, select, iframe, webview, [contenteditable]:not([contenteditable='false'])";

const layerOpen = (page: Document): boolean => [...page.querySelectorAll(LAYER)]
  .some((layer) => layer.getClientRects().length > 0 && !layer.closest("[aria-hidden='true'], [inert]"));

/**
 * Whether a press of Tab alone is free for a shortcut, asked after the focused
 * element had it. In the message input it is (a suggestion, a menu there has
 * taken it already). It is not in any other field, in a dialog or a menu, nor
 * for someone going from control to control with the keyboard: Shift+Tab
 * starts that, and from there Tab goes on.
 */
export function tabIsFree(page: Document = document): boolean {
  const at = page.activeElement;
  if (!at || at === page.body || at.closest("[data-composer-input]")) return !layerOpen(page);
  return !at.closest(FIELD) && !at.closest(LAYER) && !at.matches(":focus-visible");
}
