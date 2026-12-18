"use client";

import { useLayoutEffect, useRef } from "react";

import { fade, moveWhileSeen } from "@/lib/motion/while-seen";

/** Two row widths in 2.6 s: the gradient repeats there. */
const FLOW = [{ transform: "translateX(0)" }, { transform: "translateX(50%)" }];
/** Between 0.65 and 1, in 1.8 s. */
const BREATH = fade(54, (moment) => 0.825 - 0.175 * Math.cos(2 * Math.PI * moment));

/** The light that flows over the open conversation's row while it runs: a
 *  clip, the gradient moving in it, and the shadow over that
 *  (app/styles/base/motion.css). The two breathe each on its own: opacity on
 *  a layer around a moving one has it drawn aside first. */
export function RunningGlow() {
  const glow = useRef<HTMLSpanElement>(null);
  useLayoutEffect(() => {
    const clip = glow.current;
    if (!clip) return;
    const [flow, edge] = clip.children;
    return moveWhileSeen(clip, () => [
      { target: flow, keyframes: FLOW, steps: 78 },
      { target: flow, keyframes: BREATH, steps: 54 },
      { target: edge, keyframes: BREATH, steps: 54 },
    ]);
  }, []);
  return <span ref={glow} className="convRunningGlow" aria-hidden="true"><span className="convRunningFlow" /><span className="convRunningEdge" /></span>;
}
