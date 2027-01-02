"use client";

import { startTransition, useEffect, useLayoutEffect, useRef, useState, type ReactNode, type RefObject } from "react";
import { flushSync } from "react-dom";
import { onRailSizingChange, railsSizing } from "@/lib/tabs/canvas/rail-motion";

/**
 * Windowing for the sidebar's conversation list. The list is made of runs:
 * the projects of one section, and the rows of one project, one date
 * section, one day of Activity. Past WINDOW_MIN_ROWS rows in the list a run
 * draws its items near the scroller's view, and one empty box stands for
 * each stretch between. Every row of a list is equally high, and so are the
 * project headers and the "Show more" footers, so a run knows the height of
 * what it does not draw. What is on screen decides how many elements there
 * are, not how many conversations or projects.
 *
 * The window is measured when the list turns windowed, when a run mounts or
 * its shape changes (how many items it has, how high each is), on scroll
 * and when the list's or the scroller's size changes. A render that changes
 * none of these (opening another chat, a row's new title) reads no position
 * and sets no state, so it costs the same however long the list is. A run's
 * state is set only when the items it draws or their heights change. Items
 * about to come into view, and boxes whose heights changed, are drawn before
 * that frame paints; every other move waits for a transition. What a run is
 * told to keep (the open chat, what is being dragged) and what has the focus
 * when the window moves are drawn wherever they are.
 */
export const WINDOW_MIN_ROWS = 100;
/** Rows drawn before the list has been measured (and while its scroller
 *  has no size: a hidden sidebar, a test DOM). */
export const INITIAL_ROWS = 60;
export const OVERSCAN_PX = 900;
/** Px between two items of a run. */
export const GAP = 1;

/** Heights every run of the list reckons with. */
export interface Metrics { row: number; header: number; footer: number }

/** What they are taken to be before anything is measured. */
const UNMEASURED: Metrics = { row: 30, header: 30, footer: 24 };

interface Range { from: number; to: number }
/** The items of a run to draw, the heights last measured and the item with the focus. */
export interface Shown extends Range { metrics: Metrics; focused: string | null }

/** Which items have a part between two heights on the screen. */
type Reach = (top: number, bottom: number) => Range;

interface Run {
  element: HTMLElement;
  /** The attribute its items carry their id in. */
  item: string;
  measure: (metrics: Metrics) => Reach;
  shown: () => Shown;
  show: (next: Shown) => void;
}

/** One list's window: the runs it has and the view they are in. */
export class ListWindow {
  private on = false;
  private runs = new Set<Run>();
  /** Runs that mounted since the window last moved: drawn from a guess. */
  private fresh = new Set<Run>();
  private scope: HTMLElement | null = null;
  private cachedScroller: HTMLElement | null = null;
  private metrics = UNMEASURED;
  private metricsMeasured = { row: false, header: false, footer: false };
  private metricsDirty = true;
  /** Coalesces N child `reshaped()` calls within one React commit into a single settle pass. */
  private layoutDirty = false;
  /** Defers mid-drag wide -> narrow settle out of useLayoutEffect onto post-layout ResizeObserver. */
  deferred = false;
  private microtaskPending = false;

  /** Ref for the element (display: contents) around the list. */
  readonly scopeRef = (element: HTMLElement | null) => {
    this.scope = element;
    this.cachedScroller = element?.parentElement?.closest<HTMLElement>(".overflow-y-auto") ?? null;
  };

  /** The heights last measured: what a run that mounts draws its boxes with. */
  get heights(): Metrics {
    return this.metrics;
  }

  add(run: Run): () => void {
    this.runs.add(run);
    this.fresh.add(run);
    return () => {
      this.runs.delete(run);
      this.fresh.delete(run);
    };
  }

  get scroller(): HTMLElement | null {
    if (this.cachedScroller?.isConnected) return this.cachedScroller;
    this.cachedScroller = this.scope?.parentElement?.closest<HTMLElement>(".overflow-y-auto") ?? null;
    return this.cachedScroller;
  }

  get content(): HTMLElement | null {
    return this.scope?.parentElement ?? null;
  }

  /** The scroller's box, or null while there is nothing to window. */
  private view(): DOMRect | null {
    const view = this.on ? this.scroller?.getBoundingClientRect() : null;
    return view && view.height > 0 ? view : null;
  }

  private place(run: Run, reach: Reach, view: DOMRect): void {
    const focused = document.activeElement?.closest(`[${run.item}]`)?.getAttribute(run.item) ?? null;
    run.show({ ...reach(view.top - OVERSCAN_PX, view.bottom + OVERSCAN_PX), metrics: this.metrics, focused });
  }

  private measured(mode: "layout" | "scroll" | "resize"): Metrics {
    const last = this.metrics;
    const scope = this.scope;
    if (!scope) return last;
    const force = this.metricsDirty || (mode === "resize" && !railsSizing());
    const next = { ...last };
    for (const [key, sel] of [
      ["row", "[data-conv-row]:not([data-dragging])"],
      ["header", "[data-project-header]"],
      ["footer", "[data-project-more]"],
    ] as const) {
      if (force || !this.metricsMeasured[key]) {
        const h = scope.querySelector(sel)?.getBoundingClientRect().height;
        if (h) { next[key] = h; this.metricsMeasured[key] = true; }
      }
    }
    this.metricsDirty = false;
    return last.row === next.row && last.header === next.header && last.footer === next.footer ? last : next;
  }

  /** Flush any coalesced layout invalidation once per commit before paint. */
  flushLayout(): void {
    if (!this.layoutDirty || !this.on) { this.layoutDirty = false; return; }
    if (railsSizing()) { this.deferred = true; return; }
    this.layoutDirty = false;
    this.deferred = false;
    this.settle("layout");
  }

  private scheduleMicrotaskFlush(): void {
    if (this.microtaskPending) return;
    this.microtaskPending = true;
    queueMicrotask(() => {
      this.microtaskPending = false;
      this.flushLayout();
    });
  }

  /** The list turned windowed or back (a layout effect): what of it is in
   *  view is drawn before it paints. */
  turned(on: boolean): void {
    this.on = on;
    if (!on) { this.layoutDirty = false; this.deferred = false; return; }
    if (!this.metricsMeasured.row) this.metricsDirty = true;
    this.layoutDirty = true;
    this.flushLayout();
  }

  /** A run mounted (a project coming into view, a section unfolding) or its
   *  shape changed, in a layout effect. Coalesced so N runs reshaping in one
   *  commit settle once instead of N times. */
  reshaped(): void {
    if (!this.on) return;
    this.layoutDirty = true;
    this.scheduleMicrotaskFlush();
  }

  /** Moves the window when something within half the overscan of the view
   *  is not drawn or the heights changed, and places a run that mounted.
   *  Drawn at once (before the frame paints) only when part of the view
   *  would otherwise be blank or the boxes the wrong height; otherwise in a
   *  transition. */
  settle(mode: "layout" | "scroll" | "resize"): void {
    this.layoutDirty = false;
    this.deferred = false;
    const view = this.view();
    if (!view) return;
    const metrics = this.measured(mode);
    const missing = (reach: Reach, shown: Shown, margin: number) => {
      const { from, to } = reach(view.top - margin, view.bottom + margin);
      return from < to && (from < shown.from || to > shown.to);
    };
    const resized = metrics !== this.metrics;
    // A smaller viewport or a taller section above a run can leave every
    // visible row covered by the old window. Refit on resize either way.
    // Only a scroll within the same view can reuse the overscan unchanged.
    let moves = resized || mode === "resize";
    let blank = false;
    const runs = [...this.runs].map((run) => {
      const reach = run.measure(metrics);
      const shown = run.shown();
      if (!moves && missing(reach, shown, OVERSCAN_PX / 2)) moves = true;
      if (!blank && missing(reach, shown, 0)) blank = true;
      return { run, reach };
    });
    const placed = moves ? runs : runs.filter(({ run }) => this.fresh.has(run));
    this.fresh.clear();
    if (!placed.length) return;
    this.metrics = metrics;
    const show = () => { for (const { run, reach } of placed) this.place(run, reach, view); };
    if (!blank && !resized) startTransition(show);
    else if (mode === "layout") show();
    else if (railsSizing()) startTransition(show);
    else flushSync(show);
  }
}

/** The list's window, measured when it turns windowed and as the view moves. */
export function useListWindow(on: boolean): ListWindow {
  const [list] = useState(() => new ListWindow());
  const stateRef = useRef<{
    on: boolean;
    pending: boolean;
    raf: number;
    scroller: HTMLElement | null;
    detach: (() => void) | null;
  }>({ on, pending: false, raf: 0, scroller: null, detach: null });
  // layout-read: the window is what is within the scroller's view; an item
  // left out of it would paint as a blank stretch.
  useLayoutEffect(() => {
    stateRef.current.on = on;
    list.turned(on);
  }, [list, on]);
  // Coalesce all child `useRun` reshaped() calls from this commit into one
  // synchronous layout settle pass (O(1) no-op when nothing reshaped).
  useLayoutEffect(() => { list.flushLayout(); });
  // Keep ONE persistent ResizeObserver across `on: true <-> false` toggles so
  // it stays registered BEFORE transient per-frame `Moves.waiting` ROs.
  useEffect(() => {
    const s = stateRef.current;
    const cancelRaf = () => { if (s.raf) { cancelAnimationFrame(s.raf); s.raf = 0; } };
    const takeDeferred = () => (list.deferred ? ((list.deferred = false), true) : false);
    const { scroller, content } = list;
    if (scroller && scroller !== s.scroller) {
      s.detach?.();
      s.scroller = scroller;
      const heights = new WeakMap<Element, number>();
      const resize = typeof ResizeObserver === "undefined" ? null : new ResizeObserver((entries) => {
        let heightChanged = !entries?.length;
        let scrollerChanged = heightChanged;
        for (const { target, contentRect } of entries ?? []) {
          const h = contentRect?.height;
          const prev = heights.get(target);
          if (typeof h !== "number" || prev === undefined || Math.abs(h - prev) > 0.5) {
            if (typeof h === "number") heights.set(target, h);
            heightChanged = true;
            if (target === scroller) scrollerChanged = true;
          }
        }
        if (!s.on) return;
        if (takeDeferred()) { cancelRaf(); list.settle("resize"); return; }
        if (!heightChanged) return;
        if (railsSizing() && !scrollerChanged) { s.pending = true; return; }
        list.settle("resize");
      });
      resize?.observe(scroller);
      if (content) resize?.observe(content);
      const offSizing = onRailSizingChange(() => {
        if (!s.on || railsSizing() || (!takeDeferred() && !s.pending)) return;
        cancelRaf();
        s.pending = false;
        list.settle("resize");
      });
      s.detach = () => { cancelRaf(); offSizing(); resize?.disconnect(); };
    }
    if (!on || !scroller) return;
    const moved = () => list.settle("scroll");
    scroller.addEventListener("scroll", moved, { passive: true });
    if (list.deferred && typeof requestAnimationFrame === "function" && !s.raf) {
      s.raf = requestAnimationFrame(() => {
        s.raf = 0;
        if (s.on && takeDeferred()) list.settle("resize");
      });
    }
    return () => {
      cancelRaf();
      s.pending = false;
      scroller.removeEventListener("scroll", moved);
    };
  }, [on, list]);
  useEffect(() => () => {
    const s = stateRef.current;
    s.detach?.();
    s.detach = null;
    s.scroller = null;
  }, []);
  return list;
}

/** Whether a run draws the same: the item with the focus matters only when
 *  the window moves, to keep that item drawn. */
const same = (a: Shown, b: Shown) => a.from === b.from && a.to === b.to && a.metrics === b.metrics;

/** A run of `list`: the ref for its element and what it shows. `item` is
 *  the attribute its items carry their id in, `initial` how many of them it
 *  draws before anything is measured, `shape` a value that changes when
 *  where its items are does (their number, their heights), and only then. */
export function useRun(
  list: ListWindow, item: string, initial: () => number,
  measure: (element: HTMLElement, metrics: Metrics) => Reach, shape: string | number,
  enabled = true,
): [RefObject<HTMLDivElement | null>, Shown] {
  const element = useRef<HTMLDivElement>(null);
  const [shown, setShown] = useState<Shown>(() => ({ from: 0, to: initial(), metrics: list.heights, focused: null }));
  const latest = useRef({ measure, shown });
  useLayoutEffect(() => { latest.current = { measure, shown }; });
  useLayoutEffect(() => {
    if (!enabled) return;
    return list.add({
      element: element.current!,
      item,
      measure: (metrics) => latest.current.measure(element.current!, metrics),
      shown: () => latest.current.shown,
      show: (next) => {
        if (same(latest.current.shown, next)) return;
        latest.current.shown = next;
        setShown(next);
      },
    });
  }, [list, item, enabled]);
  // layout-read: a run that mounts or changes shape in the view draws what
  // is there before it paints.
  useLayoutEffect(() => {
    if (enabled) list.reshaped();
  }, [list, item, shape, enabled]);
  return [element, shown];
}

/** The content of a run of `count` items: those `shown` and `kept` drawn,
 *  a box for each stretch between. */
export function drawRun(
  count: number, shown: Range, kept: readonly number[],
  draw: (index: number) => ReactNode, box: (from: number, to: number) => ReactNode,
): ReactNode[] {
  const from = Math.min(shown.from, count);
  const to = Math.min(shown.to, count);
  const indexes = new Set(kept.filter((index) => index >= 0 && index < count));
  for (let index = from; index < to; index++) indexes.add(index);
  const out: ReactNode[] = [];
  let at = 0;
  for (const index of [...indexes].sort((a, b) => a - b)) {
    if (index > at) out.push(box(at, index));
    out.push(draw(index));
    at = index + 1;
  }
  if (count > at) out.push(box(at, count));
  return out;
}
