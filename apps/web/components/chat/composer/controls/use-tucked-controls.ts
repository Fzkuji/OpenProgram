"use client";

/**
 * Tucking the composer's rows away: a click on the input box's edge (a
 * band RIM_IN px inside it and RIM_OUT px outside it, clear of the text
 * and controls) gives the box a small bounce and slides the environment
 * row above it and the controls row below it behind the box, which stays
 * where it is; the next such click brings them back. The choice is
 * remembered per browser.
 *
 * The band's outer half is its own element, a transparent ring behind
 * the box (`bandRef`, RIM_OUT px larger on every side), so a click there
 * lands on the composer whatever lies under it — the chat, a DAG canvas,
 * the row above reaching close to the box. Where the ring overlaps a
 * control of that row it steps aside (pointer-events: none until the
 * pointer moves off the control). The handlers sit on the composer's
 * input area. A click in the box's inner padding (above or below the
 * text, beside the mic and send) focuses the text instead. Only the band
 * shows the hand cursor (data-tuck-rim on the area, composer.module.css).
 *
 * The state lives in a small store (TuckStore), not in the composer's
 * React state: a toggle re-renders only the two rows (tuck-row.tsx), and
 * the box covering the rows (data-tucked on the input area) and the mask
 * (use-tuck-backdrop.ts) follow it from subscriptions. Kept in the
 * composer, a toggle re-rendered the whole composer, about 8 ms (traced),
 * in the frame the slide starts.
 */
import { useCallback, useEffect, useLayoutEffect, useRef, useState, type PointerEvent, type RefObject } from "react";
import { usePrefersReducedMotion } from "@/lib/reduced-motion";
import { paneMotion } from "../input/hold-measure";

const KEY = "openprogram.composer.tucked";

function stored(): boolean {
  try { return localStorage.getItem(KEY) === "1"; } catch { return false; }
}

/** Anything in the box that is its own target: text, controls, attachments. */
const OWN_TARGET = "[data-composer-text], button, a, input, textarea, [contenteditable], [role='button'], [data-attachment-strip] *";

/** How far in from the box's edge, and out past it, a click still tucks. */
const RIM_IN = 6;
export const RIM_OUT = 6;

type Spot = "band" | "inner" | null;

/** Where the pointer is: on the edge band, in the box's own padding, or
 *  elsewhere (over something with its own job, or away from the box). */
function spotOf(event: PointerEvent<HTMLElement>, box: HTMLElement | null, band: HTMLElement | null): Spot {
  if (!box) return null;
  const target = event.target as HTMLElement;
  if (band && target === band) return "band";
  if (target.closest(OWN_TARGET) || !box.contains(target)) return null;
  const r = box.getBoundingClientRect();
  const x = event.clientX - r.left, y = event.clientY - r.top;
  return Math.min(x, y, r.width - x, r.height - y) <= RIM_IN ? "band" : "inner";
}

/** Whether a control lies under the ring at this point (the ring sits
 *  over the row above where that row reaches close to the box). */
function controlUnder(band: HTMLElement, x: number, y: number): boolean {
  const under = document.elementsFromPoint(x, y).find(e => e !== band);
  return !!under?.closest(OWN_TARGET);
}

export interface TuckSnapshot {
  /** The rows are tucked behind the box. */
  tucked: boolean;
  /** The box covers the rows: tucked, or still sliding out. */
  covering: boolean;
}

/** One composer's tuck state, outside React. */
export interface TuckStore {
  get(): TuckSnapshot;
  subscribe(listener: () => void): () => void;
  /** Flip the rows; the choice is remembered per browser. */
  toggle(): void;
  /** A slide ended: settled and out, the rows' popovers go back on top. */
  settle(): void;
}

function createTuckStore(): TuckStore {
  const initial = stored();
  let state: TuckSnapshot = { tucked: initial, covering: initial };
  const listeners = new Set<() => void>();
  const set = (next: TuckSnapshot) => {
    if (next.tucked === state.tucked && next.covering === state.covering) return;
    state = next;
    listeners.forEach((listener) => listener());
  };
  return {
    get: () => state,
    subscribe(listener) {
      listeners.add(listener);
      return () => { listeners.delete(listener); };
    },
    toggle() {
      const tucked = !state.tucked;
      try { localStorage.setItem(KEY, tucked ? "1" : "0"); } catch { /* the choice lasts this page only */ }
      set({ tucked, covering: true });
    },
    settle() {
      set({ ...state, covering: state.tucked });
    },
  };
}

export function useTuckedControls(boxRef: RefObject<HTMLElement | null>, enabled: boolean) {
  const bandRef = useRef<HTMLDivElement | null>(null);
  const [store] = useState(createTuckStore);
  const reduced = usePrefersReducedMotion();

  // The box covers the rows while they are tucked or still sliding out;
  // settled and out, the rows' own popovers go back on top of the box.
  useLayoutEffect(() => {
    const area = boxRef.current?.closest<HTMLElement>("[data-composer-input-area]");
    if (!area) return;
    const apply = () => {
      const covering = enabled && store.get().covering;
      if (covering !== area.hasAttribute("data-tucked")) area.toggleAttribute("data-tucked", covering);
    };
    apply();
    const off = store.subscribe(apply);
    return () => { off(); area.removeAttribute("data-tucked"); };
  }, [boxRef, enabled, store]);

  // The ring follows the box's own rectangle (the box is inset in its
  // stack), RIM_OUT larger on every side. It is placed post-paint in
  // useEffect and in the observer's callback, after layout, and only a side
  // that moved is written: a pane that moves resizes or recentres the box in
  // every frame, but rarely all four sides, and an unchanged value written
  // again still reaches every MutationObserver on the page.
  useEffect(() => {
    const box = boxRef.current, band = bandRef.current;
    if (!enabled || !box || !band) return;
    const set = (side: "left" | "top" | "width" | "height", px: number) => {
      const value = `${px}px`;
      if (band.style[side] !== value) band.style[side] = value;
    };
    // Every read before any write: a read after a written side made the
    // browser lay the page out again inside the callback, in each frame a
    // moving pane resized the box. While a rail or canvas pane is moving,
    // defer updating the invisible tuck ring until motion settles so this
    // observer does not dirty layout mid-frame for every downstream observer.
    let dirty = false, roDone = false, raf = 0, timer = 0;
    const place = () => {
      const l = box.offsetLeft, t = box.offsetTop, w = box.offsetWidth, h = box.offsetHeight;
      set("left", l - RIM_OUT);
      set("top", t - RIM_OUT);
      set("width", w + 2 * RIM_OUT);
      set("height", h + 2 * RIM_OUT);
    };
    const onResize = () => {
      if (paneMotion.moving()) { dirty = true; return; }
      roDone = true;
      place();
    };
    if (paneMotion.moving()) dirty = true;
    else place();
    const observer = new ResizeObserver(onResize);
    observer.observe(box);
    if (box.parentElement) observer.observe(box.parentElement);
    const offMotion = paneMotion.onChange(() => {
      if (paneMotion.moving()) {
        if (raf || timer) {
          if (raf) { cancelAnimationFrame(raf); raf = 0; }
          if (timer) { window.clearTimeout(timer); timer = 0; }
          if (!roDone) dirty = true;
        }
        return;
      }
      if (!dirty) return;
      dirty = false;
      roDone = false;
      if (raf) cancelAnimationFrame(raf);
      if (timer) { window.clearTimeout(timer); timer = 0; }
      observer.unobserve(box);
      observer.observe(box);
      raf = requestAnimationFrame(() => {
        raf = 0;
        timer = window.setTimeout(() => {
          timer = 0;
          if (!roDone) { if (paneMotion.moving()) dirty = true; else place(); }
        }, 0);
      });
    });
    return () => {
      offMotion();
      if (raf) cancelAnimationFrame(raf);
      if (timer) window.clearTimeout(timer);
      observer.disconnect();
    };
  }, [boxRef, enabled]);

  const onAreaPointerDown = useCallback((event: PointerEvent<HTMLElement>) => {
    if (!enabled || event.button !== 0) return;
    const box = boxRef.current;
    const spot = spotOf(event, box, bandRef.current);
    if (!spot || !box) return;
    if (spot === "inner") {
      // Inner padding: act like part of the text field.
      const field = box.querySelector<HTMLElement>("[data-composer-text] textarea, [data-composer-text] [contenteditable]");
      if (field) { event.preventDefault(); field.focus(); }
      return;
    }
    store.toggle();
    if (!reduced) {
      // A Web Animation of transform alone, which the compositor runs.
      box.animate([
        { transform: "scale(1)", easing: "ease-out" },
        { transform: "scale(0.985)", offset: 0.3, easing: "ease-out" },
        { transform: "scale(1.006)", offset: 0.68, easing: "ease-out" },
        { transform: "scale(1)" },
      ], { duration: 420 });
    }
  }, [boxRef, enabled, reduced, store]);

  const onAreaPointerMove = useCallback((event: PointerEvent<HTMLElement>) => {
    const area = event.currentTarget;
    const band = bandRef.current;
    if (band) {
      // The ring steps aside over a control and comes back off it.
      if (event.target === band) {
        if (controlUnder(band, event.clientX, event.clientY)) band.style.pointerEvents = "none";
      } else if (band.style.pointerEvents && !(event.target as HTMLElement).closest(OWN_TARGET)) {
        band.style.pointerEvents = "";
      }
    }
    const rim = enabled && spotOf(event, boxRef.current, band) === "band";
    if (rim !== area.hasAttribute("data-tuck-rim")) area.toggleAttribute("data-tuck-rim", rim);
  }, [boxRef, enabled]);

  const onAreaPointerLeave = useCallback((event: PointerEvent<HTMLElement>) => {
    event.currentTarget.removeAttribute("data-tuck-rim");
    if (bandRef.current) bandRef.current.style.pointerEvents = "";
  }, []);

  return { store, enabled, bandRef, onAreaPointerDown, onAreaPointerMove, onAreaPointerLeave };
}
