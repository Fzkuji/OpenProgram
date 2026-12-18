"use client";

import { useLayoutEffect, useRef } from "react";

import { moveWhileSeen, TURN } from "@/lib/motion/while-seen";

/** The light that runs round the tile of a running step, under its glyph: a
 *  sweep that turns, cut to the ring's outline by the box around it and to
 *  its width by a plate in the tile's colour (.tl-step-orbit in
 *  app/styles/chat/execution/execution-strip.css). */
export function StepOrbit() {
  const sweep = useRef<HTMLElement>(null);
  useLayoutEffect(() => {
    const turned = sweep.current;
    return turned ? moveWhileSeen(turned, () => [{ target: turned, keyframes: TURN, steps: 33 }]) : undefined;
  }, []);
  return <span className="tl-step-orbit"><i ref={sweep} /></span>;
}
