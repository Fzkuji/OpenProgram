"use client";

import { useLayoutEffect } from "react";
import type { RefObject } from "react";

/** Puts the sidebar's icons where the closed sidebar has them, at the top,
 *  when it closes with its list scrolled.
 *
 *  They scroll with the list, which stays where it is while it fades. So from
 *  the click's frame they stand lower in it by the scrolled distance, and
 *  moves.tsx takes them there. When the close has settled and the list is out
 *  of sight, the scroll position goes back to the start and the shift with
 *  it, which leaves the icons where they are. Reopened before then, they go
 *  back up with the list. On their way they have a ground (`data-returning`),
 *  so their names and the list's are never written over each other. */
export function useNavLinksReturn(
  open: boolean,
  closedSettled: boolean,
  scrollerRef: RefObject<HTMLElement | null>,
  linksRef: RefObject<HTMLElement | null>,
) {
  useLayoutEffect(() => {
    const scroller = scrollerRef.current;
    const links = linksRef.current;
    if (!scroller || !links) return;
    const scrolled = scroller.scrollTop;
    if (closedSettled && scrolled) scroller.scrollTop = 0;
    const returning = !open && !closedSettled && scrolled > 0;
    links.style.transform = returning ? `translateY(${scrolled}px)` : "";
    links.toggleAttribute("data-returning", returning);
  }, [open, closedSettled, scrollerRef, linksRef]);
}
