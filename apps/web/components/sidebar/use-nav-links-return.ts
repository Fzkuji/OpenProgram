"use client";

import { Component, useCallback, useEffect, useLayoutEffect, useRef } from "react";
import type { RefObject } from "react";

interface NavScrollSnapshotProps {
  /** Changes right before React mutates `.collapsed` / `data-rail-closed` on `#sidebar`. */
  watch: string;
  /** Runs inside `getSnapshotBeforeUpdate` while the layout tree is still clean. */
  onCapture: () => void;
}

/** Captures `scroller.scrollTop` inside `getSnapshotBeforeUpdate` — BEFORE React
 *  commits `.collapsed` / `style.width` mutations onto `#sidebar`. At that point
 *  the layout tree is still clean, so reading `scrollTop` costs 0ms instead of
 *  forcing a 32–61ms full-document style recalc on collapse Frame 0. */
export class NavScrollSnapshot extends Component<NavScrollSnapshotProps> {
  getSnapshotBeforeUpdate(before: NavScrollSnapshotProps): null {
    if (before.watch !== this.props.watch) {
      this.props.onCapture();
    }
    return null;
  }
  componentDidUpdate(): void {
    // Required pair for getSnapshotBeforeUpdate.
  }
  render(): null {
    return null;
  }
}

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
): () => void {
  const scrollTopRef = useRef(0);

  const capture = useCallback(() => {
    const scroller = scrollerRef.current;
    if (scroller) scrollTopRef.current = scroller.scrollTop;
  }, [scrollerRef]);

  useEffect(() => {
    const scroller = scrollerRef.current;
    if (!scroller) return;
    const sync = () => { scrollTopRef.current = scroller.scrollTop; };
    sync();
    scroller.addEventListener("scroll", sync, { passive: true });
    return () => scroller.removeEventListener("scroll", sync);
  }, [scrollerRef]);

  useLayoutEffect(() => {
    const scroller = scrollerRef.current;
    const links = linksRef.current;
    if (!scroller || !links) return;
    // Never read `scroller.scrollTop` here: React has just mutated `.collapsed`
    // onto `#sidebar`, so reading scrollTop synchronously would force a full
    // style recalc + layout on Frame 0. Use the pre-mutation / passive cache.
    const scrolled = scrollTopRef.current;
    if (closedSettled && scrolled > 0) {
      scroller.scrollTop = 0;
      scrollTopRef.current = 0;
    }
    const returning = !open && !closedSettled && scrolled > 0;
    links.style.transform = returning ? `translateY(${scrolled}px)` : "";
    links.toggleAttribute("data-returning", returning);
  }, [open, closedSettled, scrollerRef, linksRef]);

  return capture;
}
