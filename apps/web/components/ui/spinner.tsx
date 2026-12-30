"use client";

/**
 * Everything that turns while work goes on: one turn a second, every mark in
 * the same position, only while the mark can be seen (lib/motion/while-seen.ts).
 *
 * An HTML element turns, never an svg, so a step moves a layer of its own.
 */
import { useLayoutEffect, useRef, type ComponentProps } from "react";

import { moveWhileSeen, STEPS_A_SECOND, TURN } from "@/lib/motion/while-seen";
import { cn } from "@/lib/utils";

/** Turns `mark` whenever it can be seen; the answer ends it. */
export const turnWhileSeen = (mark: HTMLElement) =>
  moveWhileSeen(mark, () => [{ target: mark, keyframes: TURN, steps: STEPS_A_SECOND }]);

/** Turns what it holds while `active`: a refresh glyph during its refresh, a
 *  ring that is a meter at other times. */
function Turning({ active = true, className, ...props }: ComponentProps<"span"> & { active?: boolean }) {
  const mark = useRef<HTMLSpanElement>(null);
  useLayoutEffect(() => (active && mark.current ? turnWhileSeen(mark.current) : undefined), [active]);
  return (
    <span
      ref={mark}
      data-turning={active ? "" : undefined}
      className={cn("inline-flex shrink-0", className)}
      {...props}
    />
  );
}

/** The ring as alpha: a 25% track under a round-capped arc. */
const RING_MASK = "url(\"data:image/svg+xml," + encodeURIComponent(
  "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 12 12' fill='none' stroke='black' stroke-width='3'>"
  + "<circle cx='6' cy='6' r='4.5' stroke-opacity='0.25'/>"
  + "<circle cx='6' cy='6' r='4.5' stroke-linecap='round'"
  + " pathLength='100' stroke-dasharray='22 78'/></svg>",
) + "\")";
const RING = { maskImage: RING_MASK, WebkitMaskImage: RING_MASK, maskSize: "100% 100%", WebkitMaskSize: "100% 100%" } as const;

/** A turning circle. It sits next to text that already says what is running
 *  ("Checking the key…", a button's label), so on its own it is decorative and
 *  hidden from screen readers. A caller that shows it alone names it with
 *  `aria-label`, which makes it a status announcing that name.
 *
 *  `ring` is the heavy form for a mark of 12px and less, where a hairline arc
 *  would be lost: a thick arc on a faint track, in the text colour. */
function Spinner({ variant = "arc", className, style, ...props }: ComponentProps<"span"> & { variant?: "arc" | "ring" }) {
  const named = Boolean(props["aria-label"]);
  const ring = variant === "ring";
  return (
    <Turning
      role={named ? "status" : undefined}
      aria-hidden={named ? undefined : true}
      className={cn(ring ? "size-3 bg-current" : "size-4", className)}
      style={ring ? { ...RING, ...style } : style}
      {...props}
    >
      {ring ? null : (
        <svg
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          strokeWidth={2}
          strokeLinecap="round"
          strokeLinejoin="round"
          className="size-full"
          aria-hidden="true"
        >
          <path d="M21 12a9 9 0 1 1-6.219-8.56" />
        </svg>
      )}
    </Turning>
  );
}

export { Spinner, Turning };
