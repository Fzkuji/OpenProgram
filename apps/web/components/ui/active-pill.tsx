"use client";

import { createContext, useContext, useEffect, useRef, type ReactNode, type RefObject } from "react";
import { motion, useReducedMotion, type Transition } from "framer-motion";
import { cn } from "@/lib/utils";

/** Snappy critically-damped spring for shared-element list/nav selection pills:
 *  responds on frame 1, travels smoothly behind row labels, settles cleanly. */
const ACTIVE_PILL_SPRING: Transition = {
  type: "spring",
  stiffness: 520,
  damping: 38,
  mass: 0.75,
};

const INSTANT: Transition = { duration: 0 };

/** Rows in a virtual window can disappear on selection. They need the
 * same background without measuring a shared layout across row mounts. */
export const ActivePillLayout = createContext<"shared" | "static">("shared");

/**
 * Shared Framer Motion `layoutId` selection surface for `.ui-list-item` rows.
 * Covers the full border-box (`-inset-px`, compensating for `.ui-list-item`'s
 * 1px transparent border) and sits behind row labels/icons via CSS stacking
 * (`[data-active-pill]`), so switching rows glides cleanly behind text without
 * cloning a top-most overlay.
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
  const reduced = useReducedMotion();
  const classes = cn(
    "pointer-events-none absolute -inset-px overflow-hidden rounded-(--ui-list-radius)",
    className,
  );
  if (layout === "static") {
    return <span aria-hidden="true" data-active-pill="" className={classes}>{children}</span>;
  }
  return (
    <motion.span
      aria-hidden="true"
      data-active-pill=""
      layoutId={layoutId}
      transition={reduced ? INSTANT : ACTIVE_PILL_SPRING}
      className={classes}
    >
      {children}
    </motion.span>
  );
}

const SNAP_DISTANCE_Y = 72;
const SNAP_DISTANCE_X = 96;

/**
 * Persistent single-layer sliding hover surface for a list/nav container.
 * Never unmounts between rows (zero `layoutId` flying or height warping),
 * snaps and fades in when entering from outside or jumping across a large gap,
 * updates width/height instantaneously, and fades smoothly on click while
 * `<ActivePill>` arrives. Causes zero React re-renders on pointer move.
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
  const reduced = useReducedMotion();

  useEffect(() => {
    const container = containerRef.current;
    const pill = pillRef.current;
    if (!container || !pill) return;

    let visible = false;
    let currentRow: HTMLElement | null = null;
    let hideTimer: number | null = null;
    let lastX: number | null = null;
    let lastY: number | null = null;
    let lastW: number | null = null;
    let lastH: number | null = null;

    const clearHideTimer = () => {
      if (hideTimer !== null) {
        window.clearTimeout(hideTimer);
        hideTimer = null;
      }
    };

    const hide = (keepAnchor: boolean) => {
      pill.style.opacity = "0";
      visible = false;
      if (!keepAnchor) {
        lastX = null;
        lastY = null;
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
        const ar = anchor.getBoundingClientRect();
        const rr = row.getBoundingClientRect();
        const x = rr.left - ar.left + anchor.scrollLeft;
        const y = rr.top - ar.top + anchor.scrollTop;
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
          reduced
          || !visible
          || lastX === null
          || lastY === null
          || Math.abs(y - lastY) > SNAP_DISTANCE_Y
          || Math.abs(x - lastX) > SNAP_DISTANCE_X,
        );
        if (shouldSnap) {
          pill.dataset.snap = "true";
          pill.style.transform = `translate3d(${x}px, ${y}px, 0)`;
          void pill.offsetWidth;
          delete pill.dataset.snap;
        } else {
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
      currentRow = null;
      delete pill.dataset.clickFade;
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
      currentRow = null;
      hide(false);
    };

    const scroller = container.closest(".rail-scroll");
    container.addEventListener("pointerover", onPointerOver);
    container.addEventListener("pointerleave", onPointerLeave);
    container.addEventListener("click", onClick, true);
    scroller?.addEventListener("scroll", onScroll, { passive: true });
    return () => {
      clearHideTimer();
      container.removeEventListener("pointerover", onPointerOver);
      container.removeEventListener("pointerleave", onPointerLeave);
      container.removeEventListener("click", onClick, true);
      scroller?.removeEventListener("scroll", onScroll);
    };
  }, [containerRef, itemSelector, reduced]);

  return (
    <span
      ref={pillRef}
      aria-hidden="true"
      data-hover-pill=""
      className={cn(
        "pointer-events-none absolute left-0 top-0 rounded-(--ui-list-radius) bg-bg-hover opacity-0",
        className,
      )}
    />
  );
}
