"use client";

import { createContext, useContext, useEffect, useLayoutEffect, useRef, type ReactNode, type RefObject } from "react";
import { onViewportMotionChange } from "@/lib/tabs/canvas/rail-motion";
import { cn } from "@/lib/utils";

/** Exact critically-damped spring parameters matching the previous Framer Motion
 *  shared-element curve (`stiffness: 520, damping: 38, mass: 0.75`), pre-sampled
 *  into GPU-composited WAAPI `transform` keyframes so selection pills glide at
 *  locked 120Hz with zero main-thread JS rAF ticks or layout projection. */
const SPRING_STIFFNESS = 520;
const SPRING_DAMPING = 38;
const SPRING_MASS = 0.75;
const SPRING_DURATION_MS = 340;
const SPRING_SAMPLES = 34;
const HANDOFF_WINDOW_MS = 100;
const STALE_CLEANUP_MS = 140;

const OMEGA_0 = Math.sqrt(SPRING_STIFFNESS / SPRING_MASS);
const ZETA = SPRING_DAMPING / (2 * Math.sqrt(SPRING_STIFFNESS * SPRING_MASS));
const OMEGA_D = OMEGA_0 * Math.sqrt(Math.max(0, 1 - ZETA * ZETA));

/** Exact normalized spring displacement in [0, 1] at fractional time `u` in [0, 1]. */
function springProgress(u: number): number {
  if (u <= 0) return 0;
  if (u >= 1) return 1;
  const t = (u * SPRING_DURATION_MS) / 1000;
  const decay = Math.exp(-ZETA * OMEGA_0 * t);
  if (OMEGA_D > 1e-6) {
    return 1 - decay * (Math.cos(OMEGA_D * t) + ((ZETA * OMEGA_0) / OMEGA_D) * Math.sin(OMEGA_D * t));
  }
  return 1 - decay * (1 + OMEGA_0 * t);
}

const SPRING_CURVE: readonly number[] = Array.from(
  { length: SPRING_SAMPLES + 1 },
  (_, i) => springProgress(i / SPRING_SAMPLES),
);

function prefersReducedMotion(): boolean {
  return typeof window !== "undefined"
    && Boolean(window.matchMedia?.("(prefers-reduced-motion: reduce)").matches);
}

interface PillRect {
  left: number;
  top: number;
  width: number;
  height: number;
}

interface PillFlight {
  dx: number;
  dy: number;
  sx: number;
  sy: number;
  toRect: PillRect;
  startTime: number;
  duration: number;
}

interface PillRecord {
  rect: PillRect;
  unmountedAt: number;
  staleTimer: number | null;
}

interface ActiveFlight {
  anim: Animation;
  flight: PillFlight;
}

/** Per-`layoutId` handoff snapshot captured synchronously on unmount before the
 *  next active row mounts in the same React commit. */
const handoffRegistry = new Map<string, PillRecord>();

function clearHandoff(layoutId: string): void {
  const prev = handoffRegistry.get(layoutId);
  if (!prev) return;
  if (prev.staleTimer !== null && typeof window !== "undefined") {
    window.clearTimeout(prev.staleTimer);
  }
  handoffRegistry.delete(layoutId);
}

function recordHandoff(layoutId: string, rect: PillRect): void {
  clearHandoff(layoutId);
  const unmountedAt = typeof performance !== "undefined" ? performance.now() : Date.now();
  const staleTimer = typeof window !== "undefined"
    ? window.setTimeout(() => {
      const current = handoffRegistry.get(layoutId);
      if (current && current.unmountedAt === unmountedAt) handoffRegistry.delete(layoutId);
    }, STALE_CLEANUP_MS)
    : null;
  handoffRegistry.set(layoutId, { rect, unmountedAt, staleTimer });
}

function sampleFlightRect(active: ActiveFlight): PillRect {
  const now = typeof performance !== "undefined" ? performance.now() : Date.now();
  const { dx, dy, sx, sy, toRect, startTime, duration } = active.flight;
  const u = Math.max(0, Math.min(1, (now - startTime) / duration));
  const rem = 1 - springProgress(u);
  const curSx = 1 + (sx - 1) * rem;
  const curSy = 1 + (sy - 1) * rem;
  return {
    left: toRect.left + dx * rem,
    top: toRect.top + dy * rem,
    width: toRect.width * curSx,
    height: toRect.height * curSy,
  };
}

function buildSpringKeyframes(dx: number, dy: number, sx: number, sy: number, resized: boolean): Keyframe[] {
  const frames: Keyframe[] = new Array(SPRING_CURVE.length);
  for (let i = 0; i < SPRING_CURVE.length; i += 1) {
    const offset = i / SPRING_SAMPLES;
    if (i === SPRING_CURVE.length - 1) {
      frames[i] = {
        offset: 1,
        transform: resized ? "translate3d(0px, 0px, 0) scale(1, 1)" : "translate3d(0px, 0px, 0)",
      };
      continue;
    }
    const rem = 1 - SPRING_CURVE[i];
    const tx = +(dx * rem).toFixed(2);
    const ty = +(dy * rem).toFixed(2);
    if (resized) {
      const cx = +(1 + (sx - 1) * rem).toFixed(4);
      const cy = +(1 + (sy - 1) * rem).toFixed(4);
      frames[i] = { offset, transform: `translate3d(${tx}px, ${ty}px, 0) scale(${cx}, ${cy})` };
    } else {
      frames[i] = { offset, transform: `translate3d(${tx}px, ${ty}px, 0)` };
    }
  }
  return frames;
}

/** Rows in a virtual window can disappear on selection. They need the
 * same background without measuring a shared layout across row mounts. */
export const ActivePillLayout = createContext<"shared" | "static">("shared");

/**
 * Shared GPU-composited WAAPI selection surface for `.ui-list-item` rows.
 * Covers the full border-box (`-inset-px`, compensating for `.ui-list-item`'s
 * 1px transparent border) and sits behind row labels/icons via CSS stacking
 * (`[data-active-pill]`), so switching rows glides cleanly behind text on the
 * compositor thread with zero Framer Motion rAF loop or layout projection.
 */
export function ActivePill({
  layoutId,
  className,
  children,
}: {
  layoutId: string;
  className?: string;
  children?: ReactNode;
}) {
  const layout = useContext(ActivePillLayout);
  const pillRef = useRef<HTMLSpanElement | null>(null);
  const activeFlightRef = useRef<ActiveFlight | null>(null);
  const restingRectRef = useRef<PillRect | null>(null);
  const pendingFromRef = useRef<PillRect | null>(null);
  const classes = cn(
    "pointer-events-none absolute -inset-px overflow-hidden rounded-(--ui-list-radius)",
    className,
  );

  useLayoutEffect(() => {
    if (layout === "static") return;
    const el = pillRef.current;
    if (!el) return;

    const prev = handoffRegistry.get(layoutId);
    const prevSnapshot = prev ? { rect: prev.rect, unmountedAt: prev.unmountedAt } : null;
    if (prev) {
      clearHandoff(layoutId);
      pendingFromRef.current = prev.rect;
    } else {
      pendingFromRef.current = null;
    }
    restingRectRef.current = null;

    let cancelled = false;
    let settled = false;
    const scroller = el.closest?.(".rail-scroll, .overflow-y-auto, [data-scroll-container]") ?? null;
    const invalidateResting = () => { restingRectRef.current = null; };
    scroller?.addEventListener("scroll", invalidateResting, { passive: true });
    const offViewportMotion = onViewportMotionChange(invalidateResting);
    if (typeof window !== "undefined") window.addEventListener("resize", invalidateResting, { passive: true });

    const measureAndStart = () => {
      if (cancelled || settled) return;
      settled = true;
      pendingFromRef.current = null;
      if (!el.isConnected) return;
      // layout-read: runs inside one-shot post-layout ResizeObserver (pre-paint) to start WAAPI flight with 0 forced layout.
      const to = el.getBoundingClientRect();
      if (to.width <= 0 || to.height <= 0) return;
      const toRect: PillRect = { left: to.left, top: to.top, width: to.width, height: to.height };
      restingRectRef.current = toRect;
      if (!prevSnapshot) return;
      const now = typeof performance !== "undefined" ? performance.now() : Date.now();
      if (now - prevSnapshot.unmountedAt > HANDOFF_WINDOW_MS || prefersReducedMotion() || typeof el.animate !== "function") {
        return;
      }
      if (prevSnapshot.rect.width <= 0 || prevSnapshot.rect.height <= 0) return;
      const dx = prevSnapshot.rect.left - toRect.left;
      const dy = prevSnapshot.rect.top - toRect.top;
      const sx = prevSnapshot.rect.width / toRect.width;
      const sy = prevSnapshot.rect.height / toRect.height;
      const moved = Math.abs(dx) > 0.5 || Math.abs(dy) > 0.5;
      const resized = Math.abs(sx - 1) > 0.01 || Math.abs(sy - 1) > 0.01;
      if (!moved && !resized) return;
      const prevOrigin = el.style.transformOrigin;
      const prevWill = el.style.willChange;
      if (resized) el.style.transformOrigin = "0 0";
      el.style.willChange = "transform";
      const anim = el.animate(
        buildSpringKeyframes(dx, dy, sx, sy, resized),
        { duration: SPRING_DURATION_MS, easing: "linear" },
      );
      const flight: PillFlight = {
        dx,
        dy,
        sx,
        sy,
        toRect,
        startTime: now,
        duration: SPRING_DURATION_MS,
      };
      activeFlightRef.current = { anim, flight };
      const cleanupStyles = () => {
        if (activeFlightRef.current?.anim === anim) activeFlightRef.current = null;
        if (resized) el.style.transformOrigin = prevOrigin;
        el.style.willChange = prevWill;
      };
      anim.addEventListener?.("finish", cleanupStyles);
      anim.addEventListener?.("cancel", cleanupStyles);
    };

    // Defer geometry read from useLayoutEffect (pre-layout -> forces full
    // recalc/layout of newly revealed panels) to a one-shot ResizeObserver
    // (runs post-layout, pre-paint in the SAME frame -> Frame 0 glide with
    // zero forced style/layout).
    let ro: ResizeObserver | null = null;
    if (typeof ResizeObserver === "function") {
      ro = new ResizeObserver(() => {
        ro?.disconnect();
        ro = null;
        measureAndStart();
      });
      ro.observe(el);
    } else {
      measureAndStart();
    }

    return () => {
      cancelled = true;
      ro?.disconnect();
      ro = null;
      offViewportMotion();
      scroller?.removeEventListener("scroll", invalidateResting);
      if (typeof window !== "undefined") window.removeEventListener("resize", invalidateResting);
      const running = activeFlightRef.current;
      let rect: PillRect | null = null;
      if (running) {
        rect = sampleFlightRect(running);
        activeFlightRef.current = null;
        running.anim.cancel();
      } else if (pendingFromRef.current) {
        // Rapid double-switch before the first pill's post-layout RO fired:
        // forward the previous origin directly with 0 DOM reads.
        rect = pendingFromRef.current;
        pendingFromRef.current = null;
      } else if (restingRectRef.current) {
        // Reuse clean post-layout resting rect (0 forced layout on unmount!).
        rect = restingRectRef.current;
        restingRectRef.current = null;
      } else if (el.isConnected) {
        // layout-read: fallback only after container scroll/resize invalidated the cached post-layout resting rect.
        const r = el.getBoundingClientRect();
        rect = { left: r.left, top: r.top, width: r.width, height: r.height };
      }
      if (rect && rect.width > 0 && rect.height > 0) {
        recordHandoff(layoutId, rect);
      }
    };
  }, [layout, layoutId]);

  if (layout === "static") {
    return <span aria-hidden="true" data-active-pill="" className={classes}>{children}</span>;
  }
  return (
    <span
      ref={pillRef}
      aria-hidden="true"
      data-active-pill=""
      data-layout-id={layoutId}
      className={classes}
    >
      {children}
    </span>
  );
}

const SNAP_DISTANCE_Y = 72;
const SNAP_DISTANCE_X = 96;

interface AnchorGeometry {
  el: HTMLElement;
  left: number;
  top: number;
  scrollLeft: number;
  scrollTop: number;
}

/**
 * Persistent single-layer sliding hover surface for a list/nav container.
 * Never unmounts between rows (zero `layoutId` flying or height warping),
 * snaps and fades in without forced reflow when entering from outside or
 * jumping across a large gap, caches anchor/row geometry across a pointer
 * sweep, and fades smoothly on click while `<ActivePill>` arrives.
 * Causes zero React re-renders on pointer move.
 */
export function HoverTrack({
  containerRef,
  itemSelector,
  isSuppressed,
  className,
}: {
  containerRef: RefObject<HTMLElement | null>;
  itemSelector: string;
  isSuppressed?: (row: HTMLElement) => boolean;
  className?: string;
}) {
  const pillRef = useRef<HTMLSpanElement | null>(null);
  const suppressedRef = useRef(isSuppressed);
  useEffect(() => {
    suppressedRef.current = isSuppressed;
  }, [isSuppressed]);

  useEffect(() => {
    const container = containerRef.current;
    const pill = pillRef.current;
    if (!container || !pill) return;

    let visible = false;
    let currentRow: HTMLElement | null = null;
    let hideTimer: number | null = null;
    let snapRaf1: number | null = null;
    let snapRaf2: number | null = null;
    let lastX: number | null = null;
    let lastY: number | null = null;
    let lastW: number | null = null;
    let lastH: number | null = null;
    let anchorCache: AnchorGeometry | null = null;
    let rowCache = new WeakMap<HTMLElement, PillRect>();

    const clearHideTimer = () => {
      if (hideTimer !== null) {
        window.clearTimeout(hideTimer);
        hideTimer = null;
      }
    };

    const clearSnapRafs = () => {
      if (snapRaf1 !== null) {
        window.cancelAnimationFrame?.(snapRaf1);
        snapRaf1 = null;
      }
      if (snapRaf2 !== null) {
        window.cancelAnimationFrame?.(snapRaf2);
        snapRaf2 = null;
      }
    };

    const invalidateGeometry = () => {
      anchorCache = null;
      rowCache = new WeakMap();
    };

    const hide = (keepAnchor: boolean) => {
      pill.style.opacity = "0";
      visible = false;
      if (!keepAnchor) {
        lastX = null;
        lastY = null;
        invalidateGeometry();
      }
    };

    const onPointerOver = (event: PointerEvent) => {
      if (event.pointerType === "touch") return;
      if (container.closest("[data-rail-sizing]")) return;
      const target = event.target as HTMLElement | null;
      const row = target?.closest?.(itemSelector) as HTMLElement | null;
      if (row && container.contains(row)) {
        if (suppressedRef.current?.(row)) {
          // Keep lastX/lastY while crossing an active row so the glide resumes smoothly.
          clearHideTimer();
          currentRow = null;
          hide(true);
          return;
        }
        if (row === currentRow && visible) {
          clearHideTimer();
          return;
        }
        clearHideTimer();
        currentRow = row;
        delete pill.dataset.clickFade;

        const anchor = (pill.offsetParent as HTMLElement | null) ?? container;
        if (!anchorCache || anchorCache.el !== anchor) {
          const ar = anchor.getBoundingClientRect();
          anchorCache = {
            el: anchor,
            left: ar.left,
            top: ar.top,
            scrollLeft: anchor.scrollLeft,
            scrollTop: anchor.scrollTop,
          };
        }
        let rr = rowCache.get(row);
        if (!rr) {
          const measured = row.getBoundingClientRect();
          rr = { left: measured.left, top: measured.top, width: measured.width, height: measured.height };
          rowCache.set(row, rr);
        }

        const x = rr.left - anchorCache.left + anchorCache.scrollLeft;
        const y = rr.top - anchorCache.top + anchorCache.scrollTop;
        const w = rr.width;
        const h = rr.height;

        if (w !== lastW) {
          pill.style.width = `${w}px`;
          lastW = w;
        }
        if (h !== lastH) {
          pill.style.height = `${h}px`;
          lastH = h;
        }

        const shouldSnap = Boolean(
          prefersReducedMotion()
          || !visible
          || lastX === null
          || lastY === null
          || Math.abs(y - lastY) > SNAP_DISTANCE_Y
          || Math.abs(x - lastX) > SNAP_DISTANCE_X,
        );
        clearSnapRafs();
        if (shouldSnap) {
          // Snap with zero forced reflow: keep `data-snap="true"` through the
          // current paint commit so CSS suppresses the transform transition, then
          // clear it asynchronously after paint so subsequent glides ease cleanly.
          pill.dataset.snap = "true";
          pill.style.transform = `translate3d(${x}px, ${y}px, 0)`;
          if (typeof window.requestAnimationFrame === "function") {
            snapRaf1 = window.requestAnimationFrame(() => {
              snapRaf1 = null;
              snapRaf2 = window.requestAnimationFrame(() => {
                snapRaf2 = null;
                delete pill.dataset.snap;
              });
            });
          }
        } else {
          delete pill.dataset.snap;
          pill.style.transform = `translate3d(${x}px, ${y}px, 0)`;
        }
        pill.style.opacity = "1";
        visible = true;
        lastX = x;
        lastY = y;
        return;
      }
      // Crossing a 1px row gap or container padding: defer hiding briefly so
      // moving between adjacent rows glides continuously without flicker or reflow.
      currentRow = null;
      if (visible && hideTimer === null) {
        hideTimer = window.setTimeout(() => {
          hideTimer = null;
          hide(true);
        }, 32);
      }
    };

    const onPointerLeave = () => {
      clearHideTimer();
      clearSnapRafs();
      currentRow = null;
      delete pill.dataset.clickFade;
      delete pill.dataset.snap;
      hide(false);
    };

    const onClick = () => {
      clearHideTimer();
      currentRow = null;
      if (!visible) return;
      pill.dataset.clickFade = "true";
      hide(true);
    };

    const onScroll = () => {
      clearHideTimer();
      clearSnapRafs();
      currentRow = null;
      hide(false);
    };

    const resizeObserver = typeof ResizeObserver === "function"
      ? new ResizeObserver(invalidateGeometry)
      : null;
    resizeObserver?.observe(container);

    const scroller = container.closest(".rail-scroll");
    container.addEventListener("pointerover", onPointerOver);
    container.addEventListener("pointerleave", onPointerLeave);
    container.addEventListener("click", onClick, true);
    scroller?.addEventListener("scroll", onScroll, { passive: true });
    window.addEventListener?.("resize", invalidateGeometry, { passive: true });
    return () => {
      clearHideTimer();
      clearSnapRafs();
      resizeObserver?.disconnect();
      container.removeEventListener("pointerover", onPointerOver);
      container.removeEventListener("pointerleave", onPointerLeave);
      container.removeEventListener("click", onClick, true);
      scroller?.removeEventListener("scroll", onScroll);
      window.removeEventListener?.("resize", invalidateGeometry);
    };
  }, [containerRef, itemSelector]);

  return (
    <span
      ref={pillRef}
      aria-hidden="true"
      data-hover-pill=""
      style={{ contain: "layout style" }}
      className={cn(
        "pointer-events-none absolute left-0 top-0 rounded-(--ui-list-radius) bg-bg-hover opacity-0",
        className,
      )}
    />
  );
}
