"use client";

import { memo, startTransition, useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { flushSync } from "react-dom";
import type { ChatRowProps } from "./use-chat-drag";

/**
 * Windowing for the sidebar's conversation list, the transcript's approach
 * (lib/chat/history/message-window.ts) applied to its rows: past
 * WINDOW_MIN_ROWS rows, a row outside the scroller's view plus OVERSCAN_PX
 * renders as a holder, an empty box of the row's height in the row's place.
 * Section headers, gaps, project groups and drag offsets stay where they
 * are, so the list looks and scrolls the same; only the rows near the view
 * mount their menus, tooltips and handlers.
 *
 * Every row and holder carries `data-conv-row`. The window is measured
 * from them after each render and on scroll and resize: a holder about to
 * come into view is replaced before that frame paints, one further out in
 * a transition. Rows in `keep` (the open chat, the selection, the row
 * being dragged) and the focused row always render.
 */
export const WINDOW_MIN_ROWS = 100;
/** Rows rendered before the list has been measured (and while its scroller
 *  has no size: a hidden sidebar, a test DOM). */
export const INITIAL_ROWS = 60;
export const OVERSCAN_PX = 900;

const ROW_SELECTOR = "[data-conv-row]";

/** The measured window: the ids that render as rows and the heights rows
 *  were last drawn at. */
interface Live { ids: ReadonlySet<string>; heights: ReadonlyMap<string, number> }

export interface RowWindow {
  /** Whether the row at `index` (render order) renders as a holder. */
  held: (id: string, index: number) => boolean;
  /** The height the row was last drawn at, for its holder. */
  heightOf: (id: string) => number | undefined;
  /** Ref for an element (display: contents) around the list's rows. */
  scopeRef: (element: HTMLElement | null) => void;
}

const rowId = (row: HTMLElement) => row.getAttribute("data-conv-row")!;
const isHolder = (row: HTMLElement) => row.hasAttribute("data-conv-holder");

export function useRowWindow(enabled: boolean, keep: readonly (string | null | undefined)[]): RowWindow {
  const [live, setLive] = useState<Live | null>(null);
  const shown = useRef<Live | null>(null);
  const heights = useRef(new Map<string, number>());
  const scope = useRef<HTMLElement | null>(null);
  const on = useRef(enabled);
  useLayoutEffect(() => { on.current = enabled; shown.current = live; });

  /** The rows within `margin` px of the scroller's view, top to bottom, or
   *  null when the scroller has no size. */
  const rowsAround = useCallback((margin: number) => {
    const root = scope.current;
    const scroller = root?.parentElement?.closest<HTMLElement>(".overflow-y-auto");
    if (!root || !scroller) return null;
    const view = scroller.getBoundingClientRect();
    if (!(view.height > 0)) return null;
    const rows = root.querySelectorAll<HTMLElement>(ROW_SELECTOR);
    const lo = view.top - margin;
    const hi = view.bottom + margin;
    // Rows are in document order: find the first that ends below `lo`,
    // then walk on while they start above `hi`.
    let first = 0;
    let last = rows.length;
    while (first < last) {
      const mid = (first + last) >> 1;
      if (rows[mid].getBoundingClientRect().bottom < lo) first = mid + 1;
      else last = mid;
    }
    const found: HTMLElement[] = [];
    for (let index = first; index < rows.length; index++) {
      const rect = rows[index].getBoundingClientRect();
      if (rect.top > hi) break;
      found.push(rows[index]);
      if (!isHolder(rows[index]) && !rows[index].closest("[data-dragging]")) heights.current.set(rowId(rows[index]), rect.height);
    }
    return found;
  }, []);

  /** Move the window when a holder is within half the overscan of the
   *  view. In a layout effect the change paints with this frame; on scroll
   *  it does when a holder is already in view, else it is a transition. */
  const settle = useCallback((mode: "layout" | "scroll") => {
    if (!on.current) return;
    const near = rowsAround(OVERSCAN_PX / 2);
    if (!near || !near.some(isHolder)) return;
    const ids = new Set((rowsAround(OVERSCAN_PX) ?? near).map(rowId));
    const focused = document.activeElement?.closest<HTMLElement>(ROW_SELECTOR);
    if (focused) ids.add(rowId(focused));
    const current = shown.current;
    if (current && current.ids.size === ids.size && [...ids].every((id) => current.ids.has(id))) return;
    const next: Live = { ids, heights: new Map(heights.current) };
    shown.current = next;
    if (mode === "layout") setLive(next);
    else if ((rowsAround(0) ?? []).some(isHolder)) flushSync(() => setLive(next));
    else startTransition(() => setLive(next));
  }, [rowsAround]);

  // After every render: rows came, went or moved (a section folded, a
  // filter changed, the list mounted at a restored scroll).
  useLayoutEffect(() => {
    // layout-read: the window is the rows within the scroller's view; a
    // holder left in view would paint as a blank row.
    settle("layout");
  });

  useEffect(() => {
    if (!enabled) return;
    const scroller = scope.current?.parentElement?.closest<HTMLElement>(".overflow-y-auto");
    if (!scroller) return;
    const onScroll = () => settle("scroll");
    scroller.addEventListener("scroll", onScroll, { passive: true });
    const resize = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(onScroll);
    resize?.observe(scroller);
    return () => {
      scroller.removeEventListener("scroll", onScroll);
      resize?.disconnect();
    };
  }, [enabled, settle]);

  const held = (id: string, index: number) =>
    enabled && !keep.includes(id) && (live ? !live.ids.has(id) : index >= INITIAL_ROWS);
  const heightOf = (id: string) => live?.heights.get(id);
  const scopeRef = useCallback((element: HTMLElement | null) => { scope.current = element; }, []);
  return { held, heightOf, scopeRef };
}

/** A row outside the window: its box and its place in a drag, nothing else.
 *  The list renders again when any row changes; a holder given the same
 *  props does not (a plain memo, so it stays one fiber). */
export const ConvRowHolder = memo(function ConvRowHolder({ id, height, dragProps }: { id: string; height?: number; dragProps?: ChatRowProps }) {
  return (
    <div
      aria-hidden="true"
      data-conv-row={id}
      data-conv-holder=""
      data-chat-row={dragProps?.["data-chat-row"]}
      className="shrink-0"
      style={{ ...dragProps?.style, height: height ?? "var(--ui-list-h)" }}
    />
  );
});
