import { startTransition, useEffect, useState } from "react";

/** The list's width from which the sidebar lays itself out in two dimensions:
 *  1.5× the 288px default sidebar width (432px) minus the 16px outer gutter
 *  and 16px list inset. */
export const WIDE_LIST_PX = 400;
/** A card's target width for 3+ columns, the gap between cards, and what a computer's frame takes at the sides. */
const CARD_PX = 214;
const GAP_PX = 8;
const FRAME_PX = 16;
/** The list's own room at its sides. */
const LIST_INSET_PX = 16;
/** What the sidebar's card leaves of its width at the sides (--rail-open-card-w). */
const RAIL_GUTTER_PX = 16;

/** How many columns of cards stand in a list this wide; 0 while it is one
 *  stack of rows. Wide mode starts at WIDE_LIST_PX with 2 columns (188px cards)
 *  and adds a 3rd/4th column once CARD_PX (214px) cards fit. */
export const columnsFor = (width: number): number =>
  width < WIDE_LIST_PX ? 0 : Math.max(2, Math.floor((width - FRAME_PX + GAP_PX) / (CARD_PX + GAP_PX)));

/** The wide sidebar's one line of navigation:
 *  - New chat + 5 primary nav links = 6 fixed icon slots (32px each).
 *  - Search sits beside New chat as a bounded 180px field (8px horizontal
 *    margins) that compresses smoothly down to SEARCH_MIN_PX (120px).
 *  - Below SEARCH_MIN_PX remaining room, Search collapses to a 30px icon button,
 *    freeing room on the line before pinned programs fold into `⋯`. */
const LINE_ICON_PX = 32;
const FIXED_NAV_ICONS = 6;
export const SEARCH_DEFAULT_PX = 180;
export const SEARCH_MIN_PX = 120;
const SEARCH_MARGIN_PX = 8;
const FIELD_FIXED_PX = FIXED_NAV_ICONS * LINE_ICON_PX + SEARCH_MARGIN_PX + SEARCH_MIN_PX;

export interface LineLayout {
  /** Whether Search renders as an inline field (true) or a 30px icon button (false). */
  searchField: boolean;
  /** How many pinned programs fit on the line once Search collapses to a button if needed. */
  pinnedRoom: number;
}

/** Max pinned programs that still leave at least SEARCH_MIN_PX for the Search field. */
export const fieldPinnedCapFor = (width: number): number =>
  Math.floor((width - FIELD_FIXED_PX) / LINE_ICON_PX);

export function lineLayoutFor(width: number, pinnedCount: number): LineLayout {
  const safePinned = Math.max(0, pinnedCount);
  const searchField = safePinned <= fieldPinnedCapFor(width);
  const pinnedRoom = Math.max(1, Math.floor((width - (FIXED_NAV_ICONS + 1) * LINE_ICON_PX) / LINE_ICON_PX));
  return { searchField, pinnedRoom };
}

/** How many pinned programs fit on the wide sidebar's one line. */
export const lineRoomFor = (width: number): number => lineLayoutFor(width, 0).pinnedRoom;

let columns = 0;
let lineRoom = 1;
let fieldPinnedCap = -1;
const columnListeners = new Set<() => void>();
const roomListeners = new Set<() => void>();
const fieldListeners = new Set<() => void>();
let observer: ResizeObserver | null = null;

/** Takes the figures of a list this wide; returns a bitmask of changed slices
 *  (1 = columns, 2 = room, 4 = field). In narrow mode (`columns === 0`),
 *  `lineRoom` and `fieldPinnedCap` stay clamped to idle constants. */
function take(listWidth: number): number {
  const width = listWidth - LIST_INSET_PX;
  const next = columnsFor(width);
  const room = next ? lineRoomFor(width) : 1;
  const cap = next ? fieldPinnedCapFor(width) : -1;
  const mask = (next !== columns ? 1 : 0) | (room !== lineRoom ? 2 : 0) | (cap !== fieldPinnedCap ? 4 : 0);
  if (!mask) return 0;
  columns = next;
  lineRoom = room;
  fieldPinnedCap = cap;
  return mask;
}

function notify(mask: number): void {
  // Schedule breakpoint fan-out inside a single React transition so crossing
  // 400/674/896px during a fast sidebar drag NEVER forces SyncLane React work
  // synchronously inside Blink's ResizeObserver delivery turn (which stacked
  // Style#1 + Sync React commit + Style#2 + Moves.run() + Style#3 into one
  // 53-70ms LoAF). All subscribers still commit atomically in ONE transition
  // render (preserving Moves FLIP and exact 400/674/896px breakpoints with
  // zero hysteresis or velocity delay).
  startTransition(() => {
    // Targeted fan-out: 32px wide-mode `lineRoom`/`fieldPinnedCap` ticks never
    // wake `useListColumns`/`useWideList` subscribers across every ProjectGroup.
    if (mask & 1) for (const each of columnListeners) each();
    if (mask & 3) for (const each of roomListeners) each();
    if (mask & 5) for (const each of fieldListeners) each();
  });
}

/** The width the sidebar is about to be drawn with, told before anything in it
 *  is rendered. The observer tells the list's own only once a frame has been
 *  laid out: at every start a wide sidebar was drawn narrow first. */
export function startListAt(railWidth: number): void {
  if (!observer) take(railWidth - RAIL_GUTTER_PX);
}

function hasAnyListeners(): boolean {
  return columnListeners.size > 0 || roomListeners.size > 0 || fieldListeners.size > 0;
}

function subscribeTo(bucket: Set<() => void>, listener: () => void): () => void {
  bucket.add(listener);
  // The list's own box is skipped while the sidebar is closed (data-rail-hidden):
  // the one around it has its width then too, so the first opening draws one form.
  const box = document.getElementById("convSection");
  if (!observer && box && typeof ResizeObserver !== "undefined") {
    observer = new ResizeObserver(([entry]) => {
      const width = entry?.contentRect?.width ?? 0;
      if (width <= 0) return;
      const changed = take(width);
      if (changed) notify(changed);
    });
    observer.observe(box);
  }
  return () => {
    bucket.delete(listener);
    if (hasAnyListeners()) return;
    observer?.disconnect();
    observer = null;
  };
}

function useSlice<T>(bucket: Set<() => void> | null, read: () => T, key: unknown): T {
  const [state, setState] = useState(() => ({ key, value: read() }));
  if (state.key !== key) setState({ key, value: read() });
  useEffect(() => {
    if (!bucket) return;
    let cur = state.value;
    const sync = () => {
      const next = read();
      if (next === cur) return;
      cur = next;
      setState({ key, value: next });
    };
    sync();
    return subscribeTo(bucket, sync);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [bucket, key]);
  return state.value;
}

/** The list's columns of cards. The layout follows this figure, not the width
 *  itself (`wide:` in tailwind.css), so every part changes in one render and
 *  what stays can move there (moves.tsx). `#convSection` keeps the open
 *  sidebar's width while the rail is collapsed, so this does not change as the
 *  rail opens and closes. */
export const useListColumns = (): number => useSlice(columnListeners, () => columns, 0);

/** Project-mode column subscription: returns `0` and skips subscribing while
 *  `enabled` is false (Date / State / Flat modes). */
export const useProjectColumns = (enabled: boolean): number =>
  useSlice(enabled ? columnListeners : null, () => (enabled ? columns : 0), enabled);

/** As `useListColumns`, of the line over the list: how many pinned programs it has room for.
 *  When `pinnedCount` is passed, the snapshot is capped at `max(1, pinnedCount)` so dragging
 *  a wide sidebar does not re-render `<FavoritesList />` when there are no extra items to reveal. */
export const useLineRoom = (pinnedCount?: number): number =>
  useSlice(roomListeners, () => (columns ? Math.min(lineRoom, Math.max(1, pinnedCount ?? lineRoom)) : 1), pinnedCount);

/** Whether the wide sidebar's nav line has enough room to show Search as a bounded field
 *  instead of collapsing it to a 30px icon button. */
export function useSearchField(pinnedCount: number): boolean {
  const cap = Math.max(0, pinnedCount);
  return useSlice(fieldListeners, () => columns > 0 && fieldPinnedCap >= cap, cap);
}

/** Boolean wide-mode selector: stays `true` across 2 <-> 3 <-> 4 column crossings. */
export const useWideList = (): boolean => useSlice(columnListeners, () => columns > 0, 0);
