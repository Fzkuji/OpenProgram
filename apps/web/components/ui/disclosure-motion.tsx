"use client";

/**
 * Shared disclosure motion family (dual-track WAAPI drawer + morphing label).
 *
 * Used across OpenProgram for inline drawers, collapsible panels, timeline
 * disclosures, and buttons whose label changes width across states.
 *
 * Why WAAPI in `useLayoutEffect` instead of rAF-gated CSS transitions:
 * - Zero vsync / first-mount races (animates 100% deterministically on cold mount).
 * - Seamless mid-flight interruption (reads live height & opacity on rapid clicks).
 * - Outer track animates `height` so sibling flow glides without jump; inner
 *   track animates `opacity`, `translateY`, and subtle `scale` from `top center`,
 *   fading slightly ahead on close so borders are never harshly clipped.
 */
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { cn } from "@/lib/utils";

export const DISCLOSURE_EASING = "cubic-bezier(0.22, 1, 0.36, 1)";
export const DISCLOSURE_OPEN_MS = 360;
export const DISCLOSURE_CLOSE_MS = 340;
export const DISCLOSURE_CLOSE_FADE_MS = 230;
export const DISCLOSURE_LABEL_FADE_MS = 220;

export function prefersReducedMotion(): boolean {
  return typeof window !== "undefined"
    && Boolean(window.matchMedia?.("(prefers-reduced-motion: reduce)").matches);
}

const animates = (): boolean => !prefersReducedMotion()
  && typeof HTMLElement !== "undefined" && typeof HTMLElement.prototype.animate === "function";

export interface MotionDrawerProps {
  open: boolean;
  /** Keep both tracks at their current frame while the parent moves. */
  paused?: boolean;
  children: React.ReactNode;
  id?: string;
  className?: string;
  innerClassName?: string;
  /** Vertical slide offset in px on enter (default 8). */
  slidePx?: number;
  /** Subtle scale-in origin factor (default 0.985). */
  scaleFrom?: number;
  openMs?: number;
  closeMs?: number;
  fadeOutMs?: number;
}

/** Cohesive dual-track WAAPI height + inner glide/fade drawer.
 *  Mounted already open renders immediately without replaying an open motion;
 *  closing animates cleanly to 0px before unmounting its children. */
export function MotionDrawer({
  open,
  paused = false,
  children,
  id,
  className,
  innerClassName,
  slidePx = 8,
  scaleFrom = 0.985,
  openMs = DISCLOSURE_OPEN_MS,
  closeMs = DISCLOSURE_CLOSE_MS,
  fadeOutMs = DISCLOSURE_CLOSE_FADE_MS,
}: MotionDrawerProps) {
  const [mounted, setMounted] = useState(open);
  const drawerRef = useRef<HTMLDivElement | null>(null);
  const innerRef = useRef<HTMLDivElement | null>(null);
  const heightAnimRef = useRef<Animation | null>(null);
  const innerAnimRef = useRef<Animation | null>(null);
  const prevOpenRef = useRef(open);

  // Without motion a closed drawer goes at once.
  if (open !== mounted && (open || !animates())) {
    setMounted(open);
  }

  useLayoutEffect(() => {
    // layout-read: the motion starts, before paint, from the height and opacity
    // on screen and ends at the content's height; only a toggle reads them.
    const el = drawerRef.current;
    const inner = innerRef.current;
    const wasOpen = prevOpenRef.current;
    prevOpenRef.current = open;

    if (!mounted || !el || !inner) return;
    if (open === wasOpen && !heightAnimRef.current && !innerAnimRef.current) return;

    const activeHeightAnim = heightAnimRef.current;
    const activeInnerAnim = innerAnimRef.current;

    const fromHeight = activeHeightAnim
      ? el.getBoundingClientRect().height
      : (open ? 0 : el.getBoundingClientRect().height);
    const rawOpacity = activeInnerAnim
      ? parseFloat(window.getComputedStyle?.(inner).opacity || (open ? "0" : "1"))
      : (open ? 0 : 1);
    const clampedOpacity = Math.max(0, Math.min(1, Number.isFinite(rawOpacity) ? rawOpacity : (open ? 0 : 1)));
    const fromY = -slidePx * (1 - clampedOpacity);
    const scaleDelta = 1 - scaleFrom;
    const fromScale = scaleFrom + scaleDelta * clampedOpacity;

    if (activeHeightAnim) {
      activeHeightAnim.cancel();
      heightAnimRef.current = null;
    }
    if (activeInnerAnim) {
      activeInnerAnim.cancel();
      innerAnimRef.current = null;
    }

    if (!animates()) {
      delete el.dataset.animating;
      return;
    }

    if (open) {
      const targetHeight = inner.getBoundingClientRect().height;
      if (targetHeight <= 0) {
        delete el.dataset.animating;
        return;
      }

      el.dataset.animating = "true";
      const hAnim = el.animate(
        [{ height: `${fromHeight}px` }, { height: `${targetHeight}px` }],
        { duration: openMs, easing: DISCLOSURE_EASING },
      );
      const iAnim = inner.animate(
        [
          { opacity: clampedOpacity, transform: `translateY(${fromY}px) scale(${fromScale})` },
          { opacity: 1, transform: "translateY(0px) scale(1)" },
        ],
        { duration: openMs, easing: DISCLOSURE_EASING },
      );
      heightAnimRef.current = hAnim;
      innerAnimRef.current = iAnim;
      const syncAnimating = () => {
        if (!heightAnimRef.current && !innerAnimRef.current) delete el.dataset.animating;
      };
      const clearH = () => { if (heightAnimRef.current === hAnim) heightAnimRef.current = null; syncAnimating(); };
      const clearI = () => { if (innerAnimRef.current === iAnim) innerAnimRef.current = null; syncAnimating(); };
      hAnim.addEventListener("finish", clearH);
      hAnim.addEventListener("cancel", clearH);
      iAnim.addEventListener("finish", clearI);
      iAnim.addEventListener("cancel", clearI);
      return;
    }

    const closeSlide = Math.min(slidePx, 6);
    el.dataset.animating = "true";
    const hAnim = el.animate(
      [{ height: `${fromHeight}px` }, { height: "0px" }],
      { duration: closeMs, easing: DISCLOSURE_EASING, fill: "forwards" },
    );
    const iAnim = inner.animate(
      [
        { opacity: clampedOpacity, transform: `translateY(${fromY}px) scale(${fromScale})` },
        { opacity: 0, transform: `translateY(${-closeSlide}px) scale(${scaleFrom})` },
      ],
      { duration: fadeOutMs, easing: DISCLOSURE_EASING, fill: "forwards" },
    );
    heightAnimRef.current = hAnim;
    innerAnimRef.current = iAnim;

    const syncAnimating = () => {
      if (!heightAnimRef.current && !innerAnimRef.current) delete el.dataset.animating;
    };
    const onFinish = () => {
      if (heightAnimRef.current === hAnim) {
        heightAnimRef.current = null;
        innerAnimRef.current = null;
        delete el.dataset.animating;
        setMounted(false);
      }
    };
    const onCancelH = () => { if (heightAnimRef.current === hAnim) heightAnimRef.current = null; syncAnimating(); };
    const onCancelI = () => { if (innerAnimRef.current === iAnim) innerAnimRef.current = null; syncAnimating(); };
    hAnim.addEventListener("finish", onFinish);
    hAnim.addEventListener("cancel", onCancelH);
    iAnim.addEventListener("cancel", onCancelI);
  }, [open, mounted, slidePx, scaleFrom, openMs, closeMs, fadeOutMs]);

  useLayoutEffect(() => {
    if (!paused) return;
    const height = heightAnimRef.current;
    const inner = innerAnimRef.current;
    height?.pause();
    inner?.pause();
    return () => {
      height?.play();
      inner?.play();
    };
  }, [paused, open, mounted, slidePx, scaleFrom, openMs, closeMs, fadeOutMs]);

  useEffect(() => () => {
    heightAnimRef.current?.cancel();
    innerAnimRef.current?.cancel();
    heightAnimRef.current = null;
    innerAnimRef.current = null;
  }, []);

  if (!mounted) return null;
  return (
    <div
      ref={drawerRef}
      id={id}
      className={cn("op-motion-drawer", className)}
      data-slot="motion-drawer"
      data-state={open ? "open" : "closed"}
    >
      <div ref={innerRef} className={cn("op-motion-drawer-inner", innerClassName)}>
        {children}
      </div>
    </div>
  );
}

export interface MorphLabelProps {
  text: string;
  className?: string;
  innerClassName?: string;
  durationMs?: number;
  fadeMs?: number;
}

/** Deterministic width-glide + incoming micro-fade label for disclosure triggers
 *  whose text changes between states (e.g. "Show summary" ↔ "Hide summary",
 *  "Details" ↔ "Hide details", "Manage" ↔ "Hide"). */
export function MorphLabel({
  text,
  className,
  innerClassName,
  durationMs = DISCLOSURE_OPEN_MS,
  fadeMs = DISCLOSURE_LABEL_FADE_MS,
}: MorphLabelProps) {
  const outerRef = useRef<HTMLSpanElement | null>(null);
  const innerRef = useRef<HTMLSpanElement | null>(null);
  const widthAnimRef = useRef<Animation | null>(null);
  const fadeAnimRef = useRef<Animation | null>(null);
  const lastWidthRef = useRef<number | null>(null);

  useLayoutEffect(() => {
    // layout-read: the width glides, before paint, from the one on screen to the
    // new text's; only a new text reads them.
    const outer = outerRef.current;
    const inner = innerRef.current;
    if (!outer || !inner) return;

    const liveWidth = widthAnimRef.current
      ? outer.getBoundingClientRect().width
      : lastWidthRef.current;
    if (widthAnimRef.current) {
      widthAnimRef.current.cancel();
      widthAnimRef.current = null;
    }
    if (fadeAnimRef.current) {
      fadeAnimRef.current.cancel();
      fadeAnimRef.current = null;
    }

    const nextWidth = inner.getBoundingClientRect().width;
    lastWidthRef.current = nextWidth;

    if (
      liveWidth === null
      || prefersReducedMotion()
      || typeof outer.animate !== "function"
    ) {
      return;
    }

    if (Math.abs(nextWidth - liveWidth) >= 0.5) {
      const wAnim = outer.animate(
        [{ width: `${liveWidth}px` }, { width: `${nextWidth}px` }],
        { duration: durationMs, easing: DISCLOSURE_EASING },
      );
      widthAnimRef.current = wAnim;
      const clearW = () => { if (widthAnimRef.current === wAnim) widthAnimRef.current = null; };
      wAnim.addEventListener("finish", clearW);
      wAnim.addEventListener("cancel", clearW);
    }

    if (typeof inner.animate === "function") {
      const fAnim = inner.animate(
        [{ opacity: 0.45 }, { opacity: 1 }],
        { duration: fadeMs, easing: DISCLOSURE_EASING },
      );
      fadeAnimRef.current = fAnim;
      const clearF = () => { if (fadeAnimRef.current === fAnim) fadeAnimRef.current = null; };
      fAnim.addEventListener("finish", clearF);
      fAnim.addEventListener("cancel", clearF);
    }
  }, [text, durationMs, fadeMs]);

  useEffect(() => () => {
    widthAnimRef.current?.cancel();
    fadeAnimRef.current?.cancel();
    widthAnimRef.current = null;
    fadeAnimRef.current = null;
  }, []);

  return (
    <span ref={outerRef} className={cn("op-morph-label", className)} data-slot="morph-label">
      <span ref={innerRef} className={cn("op-morph-label-inner", innerClassName)}>
        {text}
      </span>
    </span>
  );
}
