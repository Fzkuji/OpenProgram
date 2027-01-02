"use client";

import { startTransition, useEffect, useState, type RefObject } from "react";
import { afterNextPaint } from "@/lib/nav/after-paint";
import { onRailMotionChange, onRailSizingChange, railsMoving, railsSizing } from "@/lib/tabs/canvas/rail-motion";

/** Overscan above and below the scroller viewport for wide-mode project cards.
 *  Large enough that fast scrolls, drawer folds, and narrow↔wide FLIP
 *  transitions never flash blank while keeping off-screen cards unmounted. */
export const WIDE_OVERSCAN_PX = 500;
/** Tighter overscan used strictly while a horizontal sidebar drag is active
 *  (vertical scroll is stationary): keeps 100% of the visible viewport plus a
 *  160px safety buffer mounted while cutting off-screen card/square mounts by
 *  ~50% on 400/674/896px crossings; expands back to WIDE_OVERSCAN_PX in a
 *  transition as soon as the drag settles. */
export const WIDE_DRAG_OVERSCAN_PX = 160;
/** Below this many project cards in a wide list section, mount all directly. */
export const WIDE_VIRTUAL_MIN_PROJECTS = 8;
/** Compact squares cards can hold up to 240 square buttons each, so virtualize
 *  at a lower card count to keep narrow↔wide crossings bounded. */
export const WIDE_SQUARES_VIRTUAL_MIN_PROJECTS = 4;
/** Minimum section-top drift before scheduling a transition re-render; smaller
 *  shifts are already absorbed by WIDE_OVERSCAN_PX with zero wasted renders. */
const SECTION_TOP_HYSTERESIS_PX = WIDE_OVERSCAN_PX / 4;
/** Fallback viewport height while unmeasured (e.g. headless DOM tests). */
const DEFAULT_VIEWPORT_HEIGHT = 900;

interface ScrollerViewport {
  scrollTop: number;
  clientHeight: number;
}

interface SectionEntry {
  el: HTMLElement;
  key?: string;
  onTop: (top: number) => void;
}

const sectionTopCache = new Map<string, number>();
let trackedScroller: HTMLElement | null = null;
let trackedViewport: ScrollerViewport = { scrollTop: 0, clientHeight: DEFAULT_VIEWPORT_HEIGHT };
const viewportListeners = new Set<() => void>();
const trackedSections = new Set<SectionEntry>();
let scrollerRo: ResizeObserver | null = null;
let scrollRaf = 0;
let cancelSync: (() => void) | null = null;
let syncAfterMotion = false;
let offMotion: (() => void) | null = null;

function notifyViewport(): void {
  for (const listener of viewportListeners) listener();
}

function onScrollerScroll(): void {
  if (!trackedScroller) return;
  const nextTop = trackedScroller.scrollTop || 0;
  if (nextTop === trackedViewport.scrollTop) return;
  trackedViewport = { ...trackedViewport, scrollTop: nextTop };
  if (scrollRaf) return;
  scrollRaf = requestAnimationFrame(() => { scrollRaf = 0; notifyViewport(); });
}

function detachScroller(): void {
  if (scrollRaf) { cancelAnimationFrame(scrollRaf); scrollRaf = 0; }
  cancelSync?.();
  cancelSync = null;
  syncAfterMotion = false;
  offMotion?.();
  offMotion = null;
  trackedScroller?.removeEventListener("scroll", onScrollerScroll);
  scrollerRo?.disconnect();
  scrollerRo = null;
  trackedScroller = null;
}

/** Coalesce all mounted wide sections into ONE post-paint layout read
 *  (afterNextPaint, when Blink's layout tree is already clean: 0ms forced
 *  layout, zero interference with Moves FLIP in the click frame). */
function scheduleSectionSync(): void {
  if (trackedSections.size === 0 || !trackedScroller) return;
  if (railsMoving()) { syncAfterMotion = true; return; }
  if (cancelSync) return;
  cancelSync = afterNextPaint(() => {
    cancelSync = null;
    if (!trackedScroller?.isConnected || trackedSections.size === 0) return;
    if (railsMoving()) { syncAfterMotion = true; return; }
    const sr = trackedScroller.getBoundingClientRect();
    if (sr.height <= 0) return;
    const scrollTop = trackedScroller.scrollTop || 0;
    const updates: Array<[SectionEntry["onTop"], number]> = [];
    for (const entry of trackedSections) {
      if (!entry.el.isConnected) continue;
      const nextTop = entry.el.getBoundingClientRect().top - sr.top + scrollTop;
      if (entry.key) sectionTopCache.set(entry.key, nextTop);
      updates.push([entry.onTop, nextTop]);
    }
    if (!updates.length) return;
    startTransition(() => { for (const [onTop, nextTop] of updates) onTop(nextTop); });
  });
}

function attachScroller(scroller: HTMLElement | null): void {
  if (!scroller || scroller === trackedScroller) return;
  detachScroller();
  trackedScroller = scroller;
  trackedViewport = {
    scrollTop: scroller.scrollTop || 0,
    clientHeight: scroller.clientHeight > 0 ? scroller.clientHeight : DEFAULT_VIEWPORT_HEIGHT,
  };
  scroller.addEventListener("scroll", onScrollerScroll, { passive: true });
  if (typeof ResizeObserver !== "undefined") {
    scrollerRo = new ResizeObserver((entries) => {
      const height = entries?.[entries.length - 1]?.contentRect?.height;
      if (typeof height !== "number" || height <= 0 || Math.abs(height - trackedViewport.clientHeight) <= 0.5) return;
      trackedViewport = { ...trackedViewport, clientHeight: height };
      notifyViewport();
    });
    scrollerRo.observe(scroller);
  }
  offMotion = onRailMotionChange(() => {
    if (railsMoving() || !syncAfterMotion) return;
    syncAfterMotion = false;
    scheduleSectionSync();
  });
}

function registerSection(scroller: HTMLElement, entry: SectionEntry): () => void {
  attachScroller(scroller);
  trackedSections.add(entry);
  scheduleSectionSync();
  return () => {
    trackedSections.delete(entry);
    if (trackedSections.size === 0) { cancelSync?.(); cancelSync = null; }
  };
}

function subscribeScroller(scroller: HTMLElement | null, listener: () => void): () => void {
  if (scroller) attachScroller(scroller);
  viewportListeners.add(listener);
  return () => {
    viewportListeners.delete(listener);
    if (viewportListeners.size === 0 && trackedSections.size === 0) detachScroller();
  };
}

/** Keep the shared scroller tracker warm even before wide mode turns on, so
 *  crossing narrow → wide reads the live scroll position with zero DOM reads. */
export function useTrackWideScroller(scrollerRef: RefObject<HTMLElement | null>): void {
  useEffect(() => {
    const scroller = scrollerRef.current;
    return scroller ? subscribeScroller(scroller, () => {}) : undefined;
  }, [scrollerRef]);
}

export function resetWideScrollerTracker(): void {
  trackedSections.clear();
  sectionTopCache.clear();
  detachScroller();
  trackedViewport = { scrollTop: 0, clientHeight: DEFAULT_VIEWPORT_HEIGHT };
}

export const cachedWideSectionTop = (key?: string): number => (key ? sectionTopCache.get(key) ?? 0 : 0);

export interface WideWindowBounds {
  /** Section-local top of the buffered visible band (px). */
  top: number;
  /** Section-local bottom of the buffered visible band (px). */
  bottom: number;
}

export interface WideSectionWindowBounds extends WideWindowBounds {
  /** Last measured/cached top offset of this section within `.rail-scroll` (px). */
  sectionTop: number;
}

/** Returns section-local buffered visible bounds `[top, bottom]` for a wide
 *  ProjectRun. Performs ZERO synchronous `getBoundingClientRect()` reads inside
 *  React commits (`useLayoutEffect` or `useEffect`): section offsets are batched
 *  once post-paint via `afterNextPaint` + `startTransition`, and minor shifts
 *  smaller than `SECTION_TOP_HYSTERESIS_PX` are absorbed by `WIDE_OVERSCAN_PX`
 *  with zero extra renders. */
export function useWideWindowBounds(
  enabled: boolean,
  elementRef: RefObject<HTMLElement | null>,
  shapeKey: string,
  sectionKey?: string,
): WideSectionWindowBounds {
  const [sectionTop, setSectionTop] = useState(() => cachedWideSectionTop(sectionKey));
  const [viewport, setViewport] = useState<ScrollerViewport>(() => trackedViewport);
  const [sizingState, setSizingState] = useState(() => ({ enabled, dragging: railsSizing() }));
  if (sizingState.enabled !== enabled) setSizingState({ enabled, dragging: railsSizing() });
  const effectiveSectionTop = sectionTop > 0 ? sectionTop : cachedWideSectionTop(sectionKey);

  useEffect(() => {
    if (!enabled) return;
    const offSizing = onRailSizingChange(() => {
      const next = railsSizing();
      const apply = () => setSizingState((prev) => (prev.enabled === enabled && prev.dragging === next ? prev : { enabled, dragging: next }));
      if (next) apply();
      else startTransition(apply);
    });
    const el = elementRef.current;
    const scroller = el?.closest<HTMLElement>(".overflow-y-auto") ?? null;
    if (!el || !scroller) return offSizing;
    const offScroll = subscribeScroller(scroller, () => {
      const next = trackedViewport;
      setViewport((prev) =>
        Math.abs(prev.scrollTop - next.scrollTop) < SECTION_TOP_HYSTERESIS_PX
        && Math.abs(prev.clientHeight - next.clientHeight) < 1
          ? prev
          : next);
    });
    const next = trackedViewport;
    setViewport((prev) =>
      prev.scrollTop === next.scrollTop && prev.clientHeight === next.clientHeight ? prev : next);
    const offSection = registerSection(scroller, {
      el,
      key: sectionKey,
      onTop: (nextTop) => {
        setSectionTop((prev) =>
          (prev === 0 && nextTop > 1) || Math.abs(prev - nextTop) >= SECTION_TOP_HYSTERESIS_PX
            ? nextTop
            : prev);
      },
    });
    return () => { offSizing(); offSection(); offScroll(); };
  }, [enabled, elementRef, sectionKey]);

  // When section structure changes (squares toggle, column count, fold),
  // schedule a single coalesced post-paint offset check — never synchronously
  // inside the click commit.
  useEffect(() => {
    if (enabled) scheduleSectionSync();
  }, [enabled, shapeKey]);

  const overscan = sizingState.dragging ? WIDE_DRAG_OVERSCAN_PX : WIDE_OVERSCAN_PX;
  const top = viewport.scrollTop - effectiveSectionTop - overscan;
  const bottom = viewport.scrollTop + viewport.clientHeight - effectiveSectionTop + overscan;
  return { top, bottom, sectionTop: effectiveSectionTop };
}

export interface RangeSlice {
  from: number;
  to: number;
  tops: number[];
}

function sliceRange(tops: number[], bounds: WideWindowBounds): RangeSlice {
  const count = tops.length - 1;
  let from = 0;
  while (from < count && tops[from + 1] <= bounds.top) from += 1;
  let to = from;
  while (to < count && tops[to] < bounds.bottom) to += 1;
  return { from, to, tops };
}

/** Compute the visible `[from, to)` index range and prefix-sum heights for one
 *  masonry column (each entry's height already includes the 8px card gap). */
export function computeColumnWindow(
  heights: readonly number[],
  bounds: WideWindowBounds,
): RangeSlice {
  const tops = new Array<number>(heights.length + 1);
  tops[0] = 0;
  for (let i = 0; i < heights.length; i += 1) tops[i + 1] = tops[i] + heights[i];
  return sliceRange(tops, bounds);
}

/** Compute the visible `[fromRow, toRow)` row band and prefix-sum row offsets
 *  for a row-aligned CSS Grid (`gap = 8px` between rows). */
export function computeGridRowWindow(
  cellHeights: readonly number[],
  columns: number,
  bounds: WideWindowBounds,
  gap = 8,
): RangeSlice {
  const rowCount = Math.ceil(cellHeights.length / columns);
  const tops = new Array<number>(rowCount + 1);
  tops[0] = 0;
  for (let row = 0; row < rowCount; row += 1) {
    let maxH = 0;
    const start = row * columns;
    const end = Math.min(cellHeights.length, start + columns);
    for (let i = start; i < end; i += 1) if (cellHeights[i] > maxH) maxH = cellHeights[i];
    tops[row + 1] = tops[row] + maxH + gap;
  }
  return sliceRange(tops, bounds);
}
