/** Open over the page: Tab stays inside the open layer. */
const LAYER = "[role='dialog'], [role='alertdialog'], [role='menu'], [role='listbox']";
const FIELD = "input, textarea, select, iframe, webview, [contenteditable]:not([contenteditable='false']), [role='textbox']";

const layerOpen = (page: Document): boolean => [...page.querySelectorAll(LAYER)]
  .some((layer) =>
    layer.getClientRects().length > 0
    && !layer.closest("[aria-hidden='true'], [inert], [data-state='closed']")
  );

/**
 * Whether a press of Tab alone is free for a shortcut, asked after the focused
 * element had it. In the message input it is (a suggestion or mention menu has
 * already consumed Tab via preventDefault). It stays Tab inside other fields
 * (forms, code editors, iframes) and whenever a modal dialog, popover, menu or
 * listbox is open; on ordinary page controls (buttons, triggers, links, tabs)
 * Tab ALWAYS triggers the shortcut instead of stepping browser focus from
 * button to button.
 */
export function tabIsFree(page: Document = document): boolean {
  if (layerOpen(page)) return false;
  const at = page.activeElement;
  if (!at || at === page.body || at.closest("[data-composer-input]")) return true;
  return !at.closest(FIELD) && !at.closest(LAYER);
}
