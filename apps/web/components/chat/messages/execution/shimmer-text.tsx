"use client";

import { useLayoutEffect, useRef, type CSSProperties } from "react";

import { fade, moveWhileSeen } from "@/lib/motion/while-seen";

/** Slices across the label: enough that the steps between their opacities
 *  cannot be told from one moving gradient. */
const SLICES = 24;
const STEPS = 27;

/** The light's peak crosses the label from 15% to 65% of the round, and lights
 *  a place for 15% of it on each side. */
const PASSES = Array.from({ length: SLICES }, (_, slice) => {
  const peak = 0.15 + (0.5 * (slice + 0.5)) / SLICES;
  return fade(STEPS, (moment) => Math.max(0, 1 - Math.abs(moment - peak) / 0.15));
});
const PLACES = PASSES.map((_, slice) => ({ "--slice": slice }) as CSSProperties);

/**
 * A label with light passing over it, left to right, while its work runs.
 * The text itself is still and muted. Over it lies the same text in the
 * bright colour, cut into slices that fade in and out as the light reaches
 * them (.tl-label-shimmer in app/styles/chat/execution/execution-strip.css).
 * A slice is cut by its own box, not by a mask: masked copies cost the
 * compositor four times as much. The slices are generated content, out of
 * the label's text, its selection and the accessibility tree.
 */
export function ShimmerText({ className, text }: { className: string; text: string }) {
  const light = useRef<HTMLSpanElement>(null);
  useLayoutEffect(() => {
    const lit = light.current;
    if (!lit) return;
    return moveWhileSeen(lit, () => Array.from(lit.children, (target, slice) => (
      { target, pseudoElement: "::before", keyframes: PASSES[slice], steps: STEPS })));
  }, []);
  return (
    <span className={className + " tl-label-shimmer"}>
      {text}
      <span ref={light} className="tl-shimmer-light" style={{ "--slices": SLICES } as CSSProperties} aria-hidden="true">
        {PLACES.map((style, slice) => <i key={slice} style={style} data-text={text} />)}
      </span>
    </span>
  );
}
