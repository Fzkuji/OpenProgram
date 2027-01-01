"use client";

/**
 * Shared disclosure motion family (dual-track WAAPI drawer + morphing label).
 *
 * Used across OpenProgram for inline drawers, collapsible panels, timeline
 * disclosures, and buttons whose label changes width across states.
 *
 * Why WAAPI in `useLayoutEffect` instead of rAF-gated CSS transitions:
 * - Zero vsync / first-mount races (animates 100% deterministically on cold mount).
 * - Seamless mid-flight interruption (batches all geometry/progress reads before
 *   cancelling prior animations so zero read-after-write forced reflows occur).
 * - Outer track animates `height` under `contain: layout paint` so sibling flow
 *   glides without jump while inner DOM never re-layouts or repaints; inner track
 *   animates GPU-composited `opacity` and `translate3d` + `scale` from `top center`,
 *   fading slightly ahead on close so borders are never harshly clipped.
 */
import { Component, createRef, useEffect, useLayoutEffect, useRef, useState } from "react";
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

/** Reads live opacity from an active WAAPI animation's computed timing without
 *  forcing a synchronous style recalc; falls back to getComputedStyle only when
 *  `effect.getComputedTiming` is unavailable (e.g. unit-test stubs). */
function readLiveOpacity(
  anim: Animation | null,
  range: readonly [number, number] | null,
  inner: HTMLElement,
  open: boolean,
): number {
  if (!anim) return open ? 0 : 1;
  const progress = anim.effect?.getComputedTiming?.().progress;
  if (typeof progress === "number" && Number.isFinite(progress) && range) {
    return Math.max(0, Math.min(1, range[0] + (range[1] - range[0]) * progress));
  }
  const raw = parseFloat(window.getComputedStyle?.(inner).opacity || (open ? "0" : "1"));
  return Math.max(0, Math.min(1, Number.isFinite(raw) ? raw : (open ? 0 : 1)));
}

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
  const innerOpacityRangeRef = useRef<readonly [number, number] | null>(null);
  const targetHeightRef = useRef<number | null>(null);
  const prevOpenRef = useRef(open);

  // Without motion a closed drawer goes at once.
  if (open !== mounted && (open || !animates())) {
    setMounted(open);
  }

  useLayoutEffect(() => {
    // layout-read: batch every geometry read before cancelling prior animations
    // or writing `data-animating` so mid-flight reversals trigger zero extra reflows.
    const el = drawerRef.current;
    const inner = innerRef.current;
    const wasOpen = prevOpenRef.current;
    prevOpenRef.current = open;

    if (!mounted || !el || !inner) return;
    if (open === wasOpen && !heightAnimRef.current && !innerAnimRef.current) return;

    const activeHeightAnim = heightAnimRef.current;
    const activeInnerAnim = innerAnimRef.current;
    const shouldAnimate = animates();

    let fromHeight = 0;
    let targetHeight = 0;
    let clampedOpacity = open ? 0 : 1;

    if (shouldAnimate) {
      fromHeight = activeHeightAnim
        ? el.getBoundingClientRect().height
        : (open ? 0 : el.getBoundingClientRect().height);
      clampedOpacity = readLiveOpacity(activeInnerAnim, innerOpacityRangeRef.current, inner, open);
      if (open) {
        // When reversing mid-flight while `inner` is scaled, prefer unscaled `offsetHeight`
        // (and cached subpixel height when unchanged) before cancelling any WAAPI track.
        if (activeInnerAnim) {
          const unscaled = inner.offsetHeight;
          if (unscaled > 0) {
            targetHeight = targetHeightRef.current !== null && Math.abs(targetHeightRef.current - unscaled) < 1
              ? targetHeightRef.current
              : unscaled;
          } else {
            targetHeight = inner.getBoundingClientRect().height;
          }
        } else {
          targetHeight = inner.getBoundingClientRect().height;
        }
        if (targetHeight > 0) targetHeightRef.current = targetHeight;
      }
    }

    const fromY = -slidePx * (1 - clampedOpacity);
    const scaleDelta = 1 - scaleFrom;
    const fromScale = scaleFrom + scaleDelta * clampedOpacity;

    // Write phase: cancel active animations only after all layout reads have finished.
    if (activeHeightAnim) {
      activeHeightAnim.cancel();
      heightAnimRef.current = null;
    }
    if (activeInnerAnim) {
      activeInnerAnim.cancel();
      innerAnimRef.current = null;
      innerOpacityRangeRef.current = null;
    }

    if (!shouldAnimate) {
      delete el.dataset.animating;
      return;
    }

    const finishBoth = () => {
      if (!heightAnimRef.current && !innerAnimRef.current) delete el.dataset.animating;
    };
    const bind = (anim: Animation, slot: "h" | "i", onDone?: () => void) => {
      const clear = () => {
        if (slot === "h") { if (heightAnimRef.current === anim) heightAnimRef.current = null; }
        else if (innerAnimRef.current === anim) { innerAnimRef.current = null; innerOpacityRangeRef.current = null; }
        finishBoth();
      };
      anim.addEventListener("cancel", clear);
      anim.addEventListener("finish", onDone ?? clear);
    };

    if (open) {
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
          { opacity: clampedOpacity, transform: `translate3d(0, ${fromY}px, 0) scale(${fromScale})` },
          { opacity: 1, transform: "translate3d(0, 0px, 0) scale(1)" },
        ],
        { duration: openMs, easing: DISCLOSURE_EASING },
      );
      heightAnimRef.current = hAnim;
      innerAnimRef.current = iAnim;
      innerOpacityRangeRef.current = [clampedOpacity, 1];
      bind(hAnim, "h");
      bind(iAnim, "i");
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
        { opacity: clampedOpacity, transform: `translate3d(0, ${fromY}px, 0) scale(${fromScale})` },
        { opacity: 0, transform: `translate3d(0, ${-closeSlide}px, 0) scale(${scaleFrom})` },
      ],
      { duration: fadeOutMs, easing: DISCLOSURE_EASING, fill: "forwards" },
    );
    heightAnimRef.current = hAnim;
    innerAnimRef.current = iAnim;
    innerOpacityRangeRef.current = [clampedOpacity, 0];
    bind(hAnim, "h", () => {
      if (heightAnimRef.current === hAnim) {
        heightAnimRef.current = innerAnimRef.current = innerOpacityRangeRef.current = null;
        delete el.dataset.animating;
        setMounted(false);
      }
    });
    bind(iAnim, "i", () => {});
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
    innerOpacityRangeRef.current = null;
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
 *  "Details" ↔ "Hide details", "Manage" ↔ "Hide").
 *
 *  Uses `getSnapshotBeforeUpdate` so initial mount and same-text re-renders
 *  perform zero `getBoundingClientRect()` forced layouts, measuring the
 *  outgoing width lazily only on the exact commit where `text` changes. */
export class MorphLabel extends Component<MorphLabelProps> {
  outer = createRef<HTMLSpanElement>();
  inner = createRef<HTMLSpanElement>();
  wAnim: Animation | null = null;
  fAnim: Animation | null = null;

  getSnapshotBeforeUpdate(prev: MorphLabelProps): number | null {
    const outer = this.outer.current;
    const inner = this.inner.current;
    if (prev.text === this.props.text || !outer || !inner || prefersReducedMotion() || typeof outer.animate !== "function") {
      return null;
    }
    return (this.wAnim ? outer : inner).getBoundingClientRect().width;
  }

  componentDidUpdate(prev: MorphLabelProps, _state: unknown, from: number | null): void {
    const outer = this.outer.current;
    const inner = this.inner.current;
    if (!outer || !inner || (prev.text === this.props.text && from === null)) return;
    // layout-read: read incoming width before cancelling active animations so
    // mid-flight retargets trigger zero read-after-write forced reflows.
    const to = from !== null ? inner.getBoundingClientRect().width : null;
    this.stop();
    if (from === null || to === null || prefersReducedMotion() || typeof outer.animate !== "function") {
      delete outer.dataset.animating;
      return;
    }
    const { durationMs = DISCLOSURE_OPEN_MS, fadeMs = DISCLOSURE_LABEL_FADE_MS } = this.props;
    const track = (key: "wAnim" | "fAnim", a: Animation) => {
      this[key] = a;
      const done = () => { if (this[key] === a) this[key] = null; if (!this.wAnim && !this.fAnim) delete outer.dataset.animating; };
      a.addEventListener("finish", done);
      a.addEventListener("cancel", done);
    };
    const resizes = Math.abs(to - from) >= 0.5;
    const fades = typeof inner.animate === "function";
    if (resizes || fades) outer.dataset.animating = "true";
    if (resizes) track("wAnim", outer.animate([{ width: `${from}px` }, { width: `${to}px` }], { duration: durationMs, easing: DISCLOSURE_EASING }));
    if (fades) track("fAnim", inner.animate([{ opacity: 0.45 }, { opacity: 1 }], { duration: fadeMs, easing: DISCLOSURE_EASING }));
  }

  stop(): void {
    this.wAnim?.cancel();
    this.fAnim?.cancel();
    this.wAnim = this.fAnim = null;
  }

  componentWillUnmount(): void {
    this.stop();
  }

  render() {
    const { text, className, innerClassName } = this.props;
    return (
      <span ref={this.outer} className={cn("op-morph-label", className)} data-slot="morph-label">
        <span ref={this.inner} className={cn("op-morph-label-inner", innerClassName)}>
          {text}
        </span>
      </span>
    );
  }
}
