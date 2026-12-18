/** The parts of a long text that are written: the browser skips the ones off
 *  screen (styles/chat/messages/bubbles.css), so a word at the end costs the
 *  same after a page as after a book. They stay in the document, so find,
 *  selection, copy and screen readers reach all of them. */

/** On a part the browser may skip. */
const WRITTEN = "data-written";

// The part takes the height it was last laid out at while it is skipped. The
// browser can remember that itself (`contain-intrinsic-size: auto`), but
// Chromium forgets it when a part is measured again, and the part falls to 0.
const laidOut = typeof ResizeObserver === "undefined" ? null : new ResizeObserver((entries) => {
  for (const { target, contentRect } of entries) {
    // Under a hidden pane a part has no height; it keeps the one noted.
    if (!contentRect.height) continue;
    (target as HTMLElement).style.setProperty("contain-intrinsic-height", `${contentRect.height}px`);
    target.setAttribute(WRITTEN, "");
  }
});

/** Let the browser skip a part that is finished, once it has been laid out. */
export function partWritten(part: Element): void {
  laidOut?.observe(part);
}

/** The part is written in again. */
export function partOpen(part: Element): void {
  laidOut?.unobserve(part);
  part.removeAttribute(WRITTEN);
}

/** The width changed: the heights noted are of the old one. */
export function measurePartsAgain(root: Element): void {
  for (const part of root.querySelectorAll(`[${WRITTEN}]`)) {
    partOpen(part);
    partWritten(part);
  }
}
