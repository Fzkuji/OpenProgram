"use client";

import type { ReactNode } from "react";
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
  const reduced = useReducedMotion();
  return (
    <motion.span
      aria-hidden="true"
      data-active-pill=""
      layoutId={layoutId}
      transition={reduced ? INSTANT : ACTIVE_PILL_SPRING}
      className={cn(
        "pointer-events-none absolute -inset-px overflow-hidden rounded-(--ui-list-radius)",
        className,
      )}
    >
      {children}
    </motion.span>
  );
}
