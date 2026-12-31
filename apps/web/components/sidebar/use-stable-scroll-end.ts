import { useEffect, type RefObject } from "react";
import { onRailSizingChange, railsSizing } from "../../lib/tabs/canvas/rail-motion.ts";

/**
 * Keep a scroller's rows still when its content shrinks near the end.
 *
 * Deleting a row from a list scrolled to the bottom makes the browser pull
 * scrollTop back, so every row above the gap slides down into it. A list
 * should close a gap from below instead. When the content shrinks, the
 * scroller keeps its scrollTop and a blank spacer at the end stands in for
 * the lost height. The spacer only ever shrinks to what is still on screen
 * as the reader scrolls up, so it leaves without moving anything.
 *
 * Closed, the sidebar draws none of its rows: that is no row deleted, and its
 * icons stand at the start.
 *
 * The room kept at the end for what lies over the list's foot (`roomRef`) is
 * not content: when it shrinks, the rows come down to the new end.
 */
export function useStableScrollEnd(
  scrollerRef: RefObject<HTMLElement | null>,
  spacerRef: RefObject<HTMLElement | null>,
  roomRef?: RefObject<HTMLElement | null>,
) {
  useEffect(() => {
    const scroller = scrollerRef.current;
    const spacer = spacerRef.current;
    if (!scroller || !spacer || typeof ResizeObserver === "undefined") return;
    let lastTop = scroller.scrollTop;
    let spare = 0;
    let needsSync = false;
    let syncRaf = 0;
    const setSpare = (value: number) => {
      const next = Math.max(0, value);
      if (next === spare) return;
      spare = next;
      spacer.style.height = spare ? `${spare}px` : "";
    };
    const contentHeight = () => scroller.scrollHeight - spare;
    const rowsHeight = () => contentHeight() - (roomRef?.current?.offsetHeight ?? 0);
    let lastRows = rowsHeight();
    const isRailSizing = () => railsSizing() || Boolean(scroller.closest("[data-rail-sizing]"));

    // Runs on every scroll and content height change. The clamp's own scroll
    // event can arrive before the resize, so either one may be first to see it.
    const settle = () => {
      const content = contentHeight();
      const rows = rowsHeight();
      const top = scroller.scrollTop;
      const atEnd = top >= scroller.scrollHeight - scroller.clientHeight - 1;
      if (rows < lastRows && top < lastTop && atEnd && !scroller.closest(".collapsed")) {
        // The content shrank and the browser pulled the reader back:
        // hold them where they were.
        setSpare(spare + lastTop - top);
        scroller.scrollTop = lastTop;
      } else {
        lastTop = top;
        // Give back whatever spacer has left the screen. scrollTop snaps
        // to device pixels, so sub-pixel differences are not a move.
        const onScreen = top + scroller.clientHeight - content;
        if (spare && onScreen < spare - 1) setSpare(onScreen);
      }
      lastRows = rows;
    };

    const childHeights = new WeakMap<Element, number>();
    const content = new ResizeObserver((entries) => {
      let heightChanged = !entries || entries.length === 0;
      for (const entry of entries ?? []) {
        const h = entry.contentRect?.height;
        if (typeof h !== "number") {
          heightChanged = true;
          continue;
        }
        const prev = childHeights.get(entry.target);
        if (prev === undefined || Math.abs(h - prev) > 0.5) {
          childHeights.set(entry.target, h);
          heightChanged = true;
        }
      }
      // During a rail width drag the list settles the ordinary way; reading
      // scrollHeight/offsetHeight here would force a full synchronous layout
      // on every drag frame.
      if (isRailSizing()) {
        setSpare(0);
        needsSync = true;
        return;
      }
      if (!heightChanged && spare === 0) return;
      settle();
    });
    let observed = false;
    const observeChildren = () => {
      if (observed) content.disconnect();
      observed = true;
      for (const child of Array.from(scroller.children)) {
        if (child !== spacer) content.observe(child);
      }
    };
    observeChildren();
    const children = new MutationObserver(observeChildren);
    children.observe(scroller, { childList: true });
    // A resized scroller (window, panel) settles the ordinary way.
    let firstViewport = true;
    let lastViewportHeight = -1;
    const viewport = new ResizeObserver((entries) => {
      const h = entries?.[entries.length - 1]?.contentRect?.height;
      if (firstViewport) {
        firstViewport = false;
        if (typeof h === "number") lastViewportHeight = h;
        return;
      }
      const heightChanged = typeof h !== "number" || lastViewportHeight < 0 || Math.abs(h - lastViewportHeight) > 0.5;
      if (typeof h === "number") lastViewportHeight = h;
      if (isRailSizing()) {
        setSpare(0);
        needsSync = true;
        return;
      }
      if (!heightChanged && spare === 0) return;
      setSpare(0);
      lastTop = scroller.scrollTop;
      lastRows = rowsHeight();
    });
    viewport.observe(scroller);
    const offSizing = onRailSizingChange(() => {
      if (railsSizing() || !needsSync) return;
      needsSync = false;
      if (syncRaf) cancelAnimationFrame(syncRaf);
      syncRaf = requestAnimationFrame(() => {
        syncRaf = 0;
        setSpare(0);
        lastTop = scroller.scrollTop;
        lastRows = rowsHeight();
      });
    });
    scroller.addEventListener("scroll", settle, { passive: true });
    return () => {
      offSizing();
      if (syncRaf) cancelAnimationFrame(syncRaf);
      content.disconnect();
      children.disconnect();
      viewport.disconnect();
      scroller.removeEventListener("scroll", settle);
      setSpare(0);
    };
  }, [scrollerRef, spacerRef, roomRef]);
}
