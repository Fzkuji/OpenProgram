/** Where the list's view ends (px from the window's top): above the details,
 *  which lie over its foot and follow it in the page (sidebar.tsx). */
export function viewBottom(scroller: HTMLElement): number {
  const { bottom } = scroller.getBoundingClientRect();
  const details = scroller.nextElementSibling?.getBoundingClientRect();
  return details?.height ? Math.min(bottom, details.top) : bottom;
}
