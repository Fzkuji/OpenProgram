"use client";

// Shared types and WAAPI runtime for the animated-icon set. Every icon exposes
// the same imperative start/stop API so a caller holds one ref type.

import { createElement, useCallback, useEffect, useImperativeHandle, useLayoutEffect, useRef, type ForwardedRef, type HTMLAttributes, type MouseEvent, type ReactNode } from "react";
import { prefersReducedMotion } from "@/lib/reduced-motion";
import { onViewportMotionChange, viewportMoving } from "@/lib/tabs/canvas/rail-motion";
import { cn } from "@/lib/utils";

export interface AnimatedNavIconHandle {
  startAnimation: () => void;
  stopAnimation: () => void;
}

export interface AnimatedNavIconProps extends HTMLAttributes<HTMLDivElement> {
  size?: number;
}

const activeCancels = new Set<() => void>();
let subscribed = false;

function watchMotion(): void {
  if (subscribed) return;
  subscribed = true;
  onViewportMotionChange((moving) => {
    if (moving && activeCancels.size) for (const fn of [...activeCancels]) fn();
  });
}

export interface WaapiTrack {
  el: SVGElement | null;
  keyframes: Keyframe[];
  options: KeyframeAnimationOptions;
  strokeDasharray?: string;
}

type RunningEntry = { anim: Animation; el: SVGElement; dash: boolean };

/** Drives an animated icon via WAAPI with zero Framer frameloop, zero resting
 *  inline styles, shared reduced-motion gating, and immediate cancellation
 *  while `viewportMoving()` is true. */
export function useWaapiIcon({
  ref,
  onMouseEnter,
  onMouseLeave,
  enterTracks,
  leaveTracks,
}: {
  ref: ForwardedRef<AnimatedNavIconHandle>;
  onMouseEnter?: (e: MouseEvent<HTMLDivElement>) => void;
  onMouseLeave?: (e: MouseEvent<HTMLDivElement>) => void;
  enterTracks: () => WaapiTrack[];
  leaveTracks?: () => WaapiTrack[];
}) {
  const controlled = useRef(false);
  const entered = useRef(false);
  const running = useRef<RunningEntry[]>([]);
  const tracksRef = useRef({ enter: enterTracks, leave: leaveTracks });
  useLayoutEffect(() => {
    tracksRef.current.enter = enterTracks;
    tracksRef.current.leave = leaveTracks;
  });

  const cancelRef = useRef<() => void>(() => {});
  const cancel = useCallback(() => {
    const list = running.current;
    if (!list.length) return;
    running.current = [];
    for (const item of list) {
      try { item.anim.cancel(); } catch { /* ignore */ }
      if (item.dash) item.el.style.strokeDasharray = "";
    }
    activeCancels.delete(cancelRef.current);
  }, []);
  useLayoutEffect(() => { cancelRef.current = cancel; }, [cancel]);

  const play = useCallback((tracks: WaapiTrack[]) => {
    cancel();
    if (prefersReducedMotion() || viewportMoving()) return;
    watchMotion();
    const next: RunningEntry[] = [];
    for (const { el, keyframes, options, strokeDasharray } of tracks) {
      if (!el || typeof el.animate !== "function") continue;
      const dash = Boolean(strokeDasharray);
      if (dash) el.style.strokeDasharray = strokeDasharray!;
      const anim = el.animate(keyframes, options);
      const entry: RunningEntry = { anim, el, dash };
      const done = () => {
        const i = running.current.indexOf(entry);
        if (i !== -1) running.current.splice(i, 1);
        if (dash) el.style.strokeDasharray = "";
        if (!running.current.length) activeCancels.delete(cancelRef.current);
      };
      anim.addEventListener?.("finish", done, { once: true });
      anim.addEventListener?.("cancel", done, { once: true });
      next.push(entry);
    }
    if (next.length) {
      running.current = next;
      activeCancels.add(cancelRef.current);
    }
  }, [cancel]);

  const startAnimation = useCallback(() => {
    if (prefersReducedMotion() || viewportMoving()) {
      cancel();
      entered.current = false;
      return;
    }
    entered.current = true;
    play(tracksRef.current.enter());
  }, [cancel, play]);

  const stopAnimation = useCallback(() => {
    const was = entered.current;
    entered.current = false;
    const leave = tracksRef.current.leave;
    if (!leave || !was || prefersReducedMotion() || viewportMoving()) {
      cancel();
      return;
    }
    play(leave());
  }, [cancel, play]);

  useImperativeHandle(ref, () => {
    controlled.current = true;
    return { startAnimation, stopAnimation };
  }, [startAnimation, stopAnimation]);

  useEffect(() => cancel, [cancel]);

  const handleMouseEnter = useCallback((e: MouseEvent<HTMLDivElement>) => {
    if (controlled.current) onMouseEnter?.(e);
    else startAnimation();
  }, [onMouseEnter, startAnimation]);

  const handleMouseLeave = useCallback((e: MouseEvent<HTMLDivElement>) => {
    if (controlled.current) onMouseLeave?.(e);
    else stopAnimation();
  }, [onMouseLeave, stopAnimation]);

  return { handleMouseEnter, handleMouseLeave };
}

/** Shared SVG frame for WAAPI-driven Lucide icons. */
export function WaapiIconBox({
  size = 28,
  className,
  children,
  ...props
}: AnimatedNavIconProps & { children: ReactNode }) {
  return createElement(
    "div",
    { className: cn("inline-flex", className), ...props },
    createElement(
      "svg",
      {
        fill: "none",
        height: size,
        stroke: "currentColor",
        strokeLinecap: "round",
        strokeLinejoin: "round",
        strokeWidth: "2",
        viewBox: "0 0 24 24",
        width: size,
        xmlns: "http://www.w3.org/2000/svg",
      },
      children,
    ),
  );
}
