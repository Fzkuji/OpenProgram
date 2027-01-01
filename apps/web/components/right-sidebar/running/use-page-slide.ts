"use client";

/** A page of the Activity panel arrives and leaves as a page on a phone
 *  does: it slides in over the overview from the right, and going back slides
 *  it off again, with the overview coming up from a little to the left and a
 *  little dimmed. A swipe towards the overview drags the page with the
 *  fingers; lifting them far or fast enough finishes the way back, and
 *  anything less lets the page spring home. The overview is in the document
 *  under the page only while the page moves. */
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { PagePull } from "./pages/activity-page-types";
import { springTo, stillMotion, swipeTurns } from "./sideways";

/** How far left the overview rests while covered, as a share of its width, and how much it dims. */
const PARALLAX = 0.24;
const DIM = 0.5;

export function usePageSlide(onLeft: () => void) {
  const layer = useRef<HTMLDivElement>(null);
  const under = useRef<HTMLElement>(null);
  const [beneath, setBeneath] = useState(false);
  const [syncTick, setSyncTick] = useState(0);
  const x = useRef(0);
  /** Cached panel width so every spring / swipe frame runs purely on GPU
   *  transform + opacity with zero per-frame `clientWidth` forced layouts. */
  const widthRef = useRef(0);
  const stop = useRef<() => void>(() => {});
  const left = useRef(onLeft);
  left.current = onLeft;
  /** The elements the slide was last put on. */
  const placed = useRef<{ page: HTMLDivElement | null; list: HTMLElement | null }>({ page: null, list: null });

  const readWidth = useCallback(() => {
    const measured = layer.current?.clientWidth || under.current?.clientWidth || widthRef.current || 0;
    if (measured > 0) widthRef.current = measured;
    return measured;
  }, []);

  const apply = useCallback((value: number) => {
    x.current = value;
    const page = layer.current;
    const list = under.current;
    placed.current = { page, list };
    if (page) page.style.transform = value ? `translate3d(${value}px,0,0)` : "";
    if (!list) return;
    // Only a page over the overview needs its width; reading it lays the
    // panel out, so an overview with no page over it is not measured.
    if (!page) {
      list.style.transform = "";
      list.style.opacity = "";
      return;
    }
    const width = widthRef.current || 1;
    const covered = Math.max(0, 1 - value / width);
    list.style.transform = covered ? `translate3d(${-PARALLAX * width * covered}px,0,0)` : "";
    list.style.opacity = covered ? String(1 - DIM * covered) : "";
  }, []);

  // Track panel resizes passively via ResizeObserver instead of reading
  // `clientWidth` inside every spring animation frame.
  useEffect(() => {
    const page = layer.current;
    const list = under.current;
    if ((!page && !list) || typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver((entries) => {
      for (const entry of entries) {
        const next = entry.contentRect.width;
        if (next > 0) widthRef.current = next;
      }
    });
    if (page) ro.observe(page);
    if (list) ro.observe(list);
    return () => ro.disconnect();
  }, [beneath, syncTick]);

  // Either element may have just entered the document: put it where the
  // slide is. Guarded by slide transitions rather than running on every render.
  useLayoutEffect(() => {
    if (placed.current.page === layer.current && placed.current.list === under.current) return;
    apply(x.current);
  }, [beneath, syncTick, apply]);

  /** Call as the page opens: it comes in from the right. */
  const enter = useCallback(() => {
    stop.current();
    const from = readWidth();
    if (stillMotion() || !from) {
      apply(0);
      setSyncTick((tick) => tick + 1);
      return;
    }
    apply(from);
    setBeneath(true);
    setSyncTick((tick) => tick + 1);
    stop.current = springTo(from, 0, 0, apply, () => setBeneath(false));
  }, [apply, readWidth]);

  /** Go back: the page slides off, then `onLeft` runs. */
  const leave = useCallback((speed = 0) => {
    stop.current();
    const to = readWidth();
    const done = () => { x.current = 0; setBeneath(false); left.current(); };
    if (stillMotion() || !to || !layer.current) { done(); return; }
    layer.current.style.pointerEvents = "none";
    setBeneath(true);
    setSyncTick((tick) => tick + 1);
    stop.current = springTo(x.current, to, speed, apply, done);
  }, [apply, readWidth]);

  /** Drop any slide under way, with nothing left moving. */
  const cut = useCallback(() => {
    stop.current();
    apply(0);
    setBeneath(false);
    setSyncTick((tick) => tick + 1);
  }, [apply]);

  const pull = useMemo<PagePull>(() => ({
    move: distance => {
      stop.current();
      const limit = widthRef.current || readWidth();
      setBeneath(true);
      apply(Math.max(0, Math.min(distance, limit || distance)));
    },
    end: (distance, speed) => {
      const limit = widthRef.current || readWidth();
      // A flick back towards the page keeps it, however far it was pulled.
      if (speed > -300 && swipeTurns(distance, speed, Math.max(64, limit * 0.33))) { leave(speed); return; }
      stop.current = springTo(x.current, 0, speed, apply, () => setBeneath(false));
    },
  }), [apply, leave, readWidth]);

  return { layer, under, beneath, enter, leave, cut, pull };
}
