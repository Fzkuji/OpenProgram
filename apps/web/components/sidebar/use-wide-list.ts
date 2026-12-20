import { useSyncExternalStore } from "react";

/** The list's width from which the sidebar lays itself out in two dimensions. */
export const WIDE_LIST_PX = 520;
/** A card's smallest width, the gap between cards, and what a computer's frame takes at the sides. */
const CARD_PX = 214;
const GAP_PX = 8;
const FRAME_PX = 16;
/** The list's own room at its sides. */
const LIST_INSET_PX = 16;

/** How many columns of cards stand in a list this wide; 0 while it is one
 *  stack of rows. */
export const columnsFor = (width: number): number =>
  width < WIDE_LIST_PX ? 0 : Math.floor((width - FRAME_PX + GAP_PX) / (CARD_PX + GAP_PX));

/** The wide sidebar's one line of navigation: what its own icons, the gap before Search and Search at its smallest take of it. */
const LINE_FIXED_PX = 6 * 32 + 6 + 180;
const LINE_ICON_PX = 32;
/** How many more icons that line has room for. */
export const lineRoomFor = (width: number): number => Math.max(1, Math.floor((width - LINE_FIXED_PX) / LINE_ICON_PX));

let columns = 0;
let lineRoom = 1;
const listeners = new Set<() => void>();
let observer: ResizeObserver | null = null;

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  // The list's own box is skipped while the sidebar is closed (data-rail-hidden):
  // the one around it has its width then too, so the first opening draws one form.
  const box = document.getElementById("convSection");
  if (!observer && box && typeof ResizeObserver !== "undefined") {
    observer = new ResizeObserver(([entry]) => {
      const width = entry.contentRect.width - LIST_INSET_PX;
      const next = columnsFor(width);
      const room = lineRoomFor(width);
      if (next === columns && room === lineRoom) return;
      columns = next;
      lineRoom = room;
      for (const each of listeners) each();
    });
    observer.observe(box);
  }
  return () => {
    listeners.delete(listener);
    if (listeners.size) return;
    observer?.disconnect();
    observer = null;
  };
}

/** The list's columns of cards. The layout follows this figure, not the width
 *  itself (`wide:` and --list-columns, tailwind.css), so every part changes in
 *  one render and what stays can move there (moves.tsx). `#convSection` keeps the
 *  open sidebar's width while the rail is collapsed, so this does not change
 *  as the rail opens and closes. */
export const useListColumns = (): number => useSyncExternalStore(subscribe, () => columns, () => 0);

/** As `useListColumns`, of the line over the list: how many pinned programs it has room for. */
export const useLineRoom = (): number => useSyncExternalStore(subscribe, () => lineRoom, () => 1);

export const useWideList = (): boolean => useListColumns() > 0;
