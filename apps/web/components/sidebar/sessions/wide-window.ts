"use client";

import { startTransition, useEffect, useState, type RefObject } from "react";
import { afterNextPaint } from "@/lib/nav/after-paint";
import { onRailMotionChange, railsMoving } from "@/lib/tabs/canvas/rail-motion";

/** Overscan above and below the scroller viewport for wide-mode project cards.
 *  Large enough that fast scrolls, drawer folds, and narrow↔wide FLIP
 *  transitions never flash blank while keeping off-screen cards unmounted. */
export const WIDE_OVERSCAN_PX = 500;
/** Below this many project cards in a wide section, mount all directly. */
export const WIDE_VIRTUAL_MIN_PROJECTS = 8;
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
  onTop: (top: number) => void;
}

/** Shared passive viewport tracker for the sidebar's `.rail-scroll` container.
 *  Maintains live `scrollTop` and `clientHeight` with ONE passive scroll listener
 *  and ONE height-only ResizeObserver, AND batches section-offset reads into ONE
 *  post-paint pass (afterNextPaint, when Blink's layout tree is already clean)
 *  so toggling list↔squares or folding a wide project card triggers ZERO
 *  synchronous forced layouts or cascading same-frame commits. */
class WideScrollerTracker {
  private scroller: HTMLElement | null = null;
  private viewport: ScrollerViewport = { scrollTop: 0, clientHeight: DEFAULT_VIEWPORT_HEIGHT };
  private listeners = new Set<() => void>();
  private sections = new Set<SectionEntry>();
  private resizeObserver: ResizeObserver | null = null;
  private raf = 0;
  private cancelSectionSync: (() => void) | null = null;
  private sectionSyncPendingAfterMotion = false;
  private offMotion: (() => void) | null = null;

  snapshot(): ScrollerViewport {
    return this.viewport;
  }

  attach(scroller: HTMLElement | null): void {
    if (!scroller || scroller === this.scroller) return;
    this.detach();
    this.scroller = scroller;
    this.viewport = {
      scrollTop: scroller.scrollTop || 0,
      clientHeight: scroller.clientHeight > 0 ? scroller.clientHeight : DEFAULT_VIEWPORT_HEIGHT,
    };
    scroller.addEventListener("scroll", this.onScroll, { passive: true });
    if (typeof ResizeObserver !== "undefined") {
      this.resizeObserver = new ResizeObserver((entries) => {
        const height = entries?.[entries.length - 1]?.contentRect?.height;
        if (typeof height !== "number" || height <= 0) return;
        if (Math.abs(height - this.viewport.clientHeight) <= 0.5) return;
        this.viewport = { ...this.viewport, clientHeight: height };
        this.notify();
      });
      this.resizeObserver.observe(scroller);
    }
    this.offMotion = onRailMotionChange(() => {
      if (railsMoving() || !this.sectionSyncPendingAfterMotion) return;
      this.sectionSyncPendingAfterMotion = false;
      this.scheduleSectionSync();
    });
  }

  private detach(): void {
    if (this.raf) {
      cancelAnimationFrame(this.raf);
      this.raf = 0;
    }
    this.cancelSectionSync?.();
    this.cancelSectionSync = null;
    this.sectionSyncPendingAfterMotion = false;
    this.offMotion?.();
    this.offMotion = null;
    this.scroller?.removeEventListener("scroll", this.onScroll);
    this.resizeObserver?.disconnect();
    this.resizeObserver = null;
    this.scroller = null;
  }

  private onScroll = (): void => {
    const scroller = this.scroller;
    if (!scroller) return;
    const nextTop = scroller.scrollTop || 0;
    if (nextTop === this.viewport.scrollTop) return;
    this.viewport = { ...this.viewport, scrollTop: nextTop };
    if (this.raf) return;
    this.raf = requestAnimationFrame(() => {
      this.raf = 0;
      this.notify();
    });
  };

  private notify(): void {
    for (const listener of this.listeners) listener();
  }

  /** Coalesce all mounted wide sections into ONE post-paint layout read
   *  (afterNextPaint, when Blink's layout tree is already clean: 0ms forced
   *  layout, zero interference with Moves FLIP in the click frame). */
  scheduleSectionSync(): void {
    if (this.sections.size === 0 || !this.scroller) return;
    if (railsMoving()) {
      this.sectionSyncPendingAfterMotion = true;
      return;
    }
    if (this.cancelSectionSync) return;
    this.cancelSectionSync = afterNextPaint(() => {
      this.cancelSectionSync = null;
      const scroller = this.scroller;
      if (!scroller || !scroller.isConnected || this.sections.size === 0) return;
      if (railsMoving()) {
        this.sectionSyncPendingAfterMotion = true;
        return;
      }
      const sr = scroller.getBoundingClientRect();
      if (sr.height <= 0) return;
      const scrollTop = scroller.scrollTop || 0;
      // Read ALL section rects first, then dispatch updates in one transition.
      const updates: Array<{ onTop: (top: number) => void; nextTop: number }> = [];
      for (const entry of this.sections) {
        if (!entry.el.isConnected) continue;
        const er = entry.el.getBoundingClientRect();
        updates.push({ onTop: entry.onTop, nextTop: er.top - sr.top + scrollTop });
      }
      if (updates.length === 0) return;
      startTransition(() => {
        for (const { onTop, nextTop } of updates) onTop(nextTop);
      });
    });
  }

  registerSection(scroller: HTMLElement, entry: SectionEntry): () => void {
    this.attach(scroller);
    this.sections.add(entry);
    this.scheduleSectionSync();
    return () => {
      this.sections.delete(entry);
      if (this.sections.size === 0) {
        this.cancelSectionSync?.();
        this.cancelSectionSync = null;
      }
    };
  }

  subscribe(scroller: HTMLElement | null, listener: () => void): () => void {
    if (scroller) this.attach(scroller);
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
      if (this.listeners.size === 0 && this.sections.size === 0) this.detach();
    };
  }

  /** Test helper for resetting between isolated DOM mounts. */
  reset(): void {
    this.sections.clear();
    this.detach();
    this.viewport = { scrollTop: 0, clientHeight: DEFAULT_VIEWPORT_HEIGHT };
  }
}

const tracker = new WideScrollerTracker();

/** Keep the shared scroller tracker warm even before wide mode turns on, so
 *  crossing narrow → wide reads the live scroll position with zero DOM reads. */
export function useTrackWideScroller(scrollerRef: RefObject<HTMLElement | null>): void {
  useEffect(() => {
    const scroller = scrollerRef.current;
    if (!scroller) return;
    return tracker.subscribe(scroller, () => {});
  }, [scrollerRef]);
}

export function resetWideScrollerTracker(): void {
  tracker.reset();
}

export interface WideWindowBounds {
  /** Section-local top of the buffered visible band (px). */
  top: number;
  /** Section-local bottom of the buffered visible band (px). */
  bottom: number;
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
): WideWindowBounds {
  const [sectionTop, setSectionTop] = useState(0);
  const [viewport, setViewport] = useState<ScrollerViewport>(() => tracker.snapshot());

  useEffect(() => {
    if (!enabled) return;
    const el = elementRef.current;
    const scroller = el?.closest<HTMLElement>(".overflow-y-auto") ?? null;
    if (!el || !scroller) return;
    const syncViewport = () => {
      const next = tracker.snapshot();
      setViewport((prev) =>
        Math.abs(prev.scrollTop - next.scrollTop) < SECTION_TOP_HYSTERESIS_PX
        && Math.abs(prev.clientHeight - next.clientHeight) < 1
          ? prev
          : next);
    };
    const offScroll = tracker.subscribe(scroller, syncViewport);
    const next = tracker.snapshot();
    setViewport((prev) =>
      prev.scrollTop === next.scrollTop && prev.clientHeight === next.clientHeight ? prev : next);
    const offSection = tracker.registerSection(scroller, {
      el,
      onTop: (nextTop) => {
        setSectionTop((prev) =>
          (prev === 0 && nextTop > 1) || Math.abs(prev - nextTop) >= SECTION_TOP_HYSTERESIS_PX
            ? nextTop
            : prev);
      },
    });
    return () => {
      offSection();
      offScroll();
    };
  }, [enabled, elementRef]);

  // When section structure changes (squares toggle, column count, fold),
  // schedule a single coalesced post-paint offset check — never synchronously
  // inside the click commit.
  useEffect(() => {
    if (!enabled) return;
    tracker.scheduleSectionSync();
  }, [enabled, shapeKey]);

  const top = viewport.scrollTop - sectionTop - WIDE_OVERSCAN_PX;
  const bottom = viewport.scrollTop + viewport.clientHeight - sectionTop + WIDE_OVERSCAN_PX;
  return { top, bottom };
}

export interface RangeSlice {
  from: number;
  to: number;
  tops: number[];
}

/** Compute the visible `[from, to)` index range and prefix-sum heights for one
 *  masonry column (each entry's height already includes the 8px card gap). */
export function computeColumnWindow(
  heights: readonly number[],
  bounds: WideWindowBounds,
): RangeSlice {
  const tops = new Array<number>(heights.length + 1);
  tops[0] = 0;
  for (let i = 0; i < heights.length; i += 1) {
    tops[i + 1] = tops[i] + heights[i];
  }
  let from = 0;
  while (from < heights.length && tops[from + 1] <= bounds.top) from += 1;
  let to = from;
  while (to < heights.length && tops[to] < bounds.bottom) to += 1;
  return { from, to, tops };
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
    for (let i = start; i < end; i += 1) {
      if (cellHeights[i] > maxH) maxH = cellHeights[i];
    }
    tops[row + 1] = tops[row] + maxH + gap;
  }
  let from = 0;
  while (from < rowCount && tops[from + 1] <= bounds.top) from += 1;
  let to = from;
  while (to < rowCount && tops[to] < bounds.bottom) to += 1;
  return { from, to, tops };
}
