"use client";

import { useId, useLayoutEffect, useRef, type ReactNode } from "react";
import type { MachineSystem } from "@/lib/machines/store";
import { moveWhileSeen } from "@/lib/motion/while-seen";

/** Standard monochrome Apple silhouette split into body and leaf so the leaf can sway while running. */
export const MAC_BODY = "M12.152 6.896c-.948 0-2.415-1.078-3.96-1.04-2.04.027-3.91 1.183-4.961 3.014-2.117 3.675-.546 9.103 1.519 12.09 1.013 1.454 2.208 3.09 3.792 3.039 1.52-.065 2.09-.987 3.935-.987 1.831 0 2.35.987 3.96.948 1.637-.026 2.676-1.48 3.676-2.948 1.156-1.688 1.636-3.325 1.662-3.415-.039-.013-3.182-1.221-3.22-4.857-.026-3.04 2.48-4.494 2.597-4.559-1.429-2.09-3.623-2.324-4.39-2.376-2-.156-3.675 1.09-4.61 1.09z";
export const MAC_LEAF = "M15.53 3.83c.843-1.012 1.4-2.427 1.245-3.83-1.207.052-2.662.805-3.532 1.818-.78.896-1.454 2.338-1.273 3.714 1.338.104 2.715-.688 3.559-1.701";
/** Optically balance the Apple silhouette in the 24x24 box: MAC_BODY holds ~95%
 *  of the ink area (y = 5.79..24.00, body centroid y = 14.75) while the small
 *  leaf sits at y = 0..5.54. A gentle -1 SVG unit lift (body bottom 23.00,
 *  leaf top -1.00) removes the bottom droop beside text and neighboring icons
 *  without pushing the leaf noticeably above the 16px icon line. */
const MAC_OPTICAL_TRANSFORM = "translate(0 -1)";

/** Ionicons official Tux silhouette (viewBox 0 0 512 512) and its two foot interior cutouts
 *  used to mask the body behind the foreground animated feet. */
export const LINUX_TUX = "M443.66 405.05c-1.46-.79-2.85-1.54-4-2.2c-6.47-3.83-13-10.52-11.85-17.83c2.42-15.94 2.89-23.47-.49-28.79a15.6 15.6 0 0 0-7.67-6.2v-.06c1.41-2.56 2.26-5.66 2.83-10.12c1.44-11-5-44-13.7-70.7c-8.08-24.68-29.24-50-44.7-68.56l-3.61-4.34c-23.88-28.93-24.34-38.19-26.55-82.67c-.32-6.47-.69-13.8-1.17-22C329.87 41.43 304 16 256 16c-25.2 0-44.62 7.15-57.72 21.26C187.79 48.55 182 64 182 80.78c0 29.52 2 53 2.15 54.29c1.4 35.7 1 41.22-8.31 57.55c-2.23 3.93-8.38 10.87-14.89 18.21c-8.48 9.57-18.09 20.41-23.36 29.22c-3.77 6.31-5.88 12.63-8.11 19.33c-3.4 10.21-7.26 21.78-18.15 36.57c-12.57 17.07-15.52 29.61-11 47.45c-4.94 6.45-4.83 14.37-4.75 20.23a25.8 25.8 0 0 1-.3 6.09c-2.29 7.59-12.42 9.4-22 10.18c-1.58.12-3.1.21-4.55.29c-7.26.39-13.53.74-17.13 6.3c-3.47 5.36-1.12 13.8 2.14 25.48c.72 2.58 1.46 5.25 2.19 8.06c1.83 7-.16 10.48-2.68 14.84c-2.44 4.21-5.21 9-5.21 17.55c0 14.67 20 18 43.05 21.94c7.36 1.24 15 2.53 22.63 4.24a225.6 225.6 0 0 1 34.08 10.68c9.72 3.73 17.4 6.68 26.43 6.68c16.18 0 28.25-9.77 39.92-19.21l2.15-1.75c5.53-4.49 21.5-4 34.34-3.64c3.46.1 6.73.2 9.65.2h6.22c13.48-.08 31.94-.18 42.23 2.5c3.75 1 6.2 3.72 9.29 7.19c5.87 6.56 13.17 14.75 33.39 14.75c19.39 0 29.55-8.71 41.32-18.8c7.16-6.13 14.56-12.48 25.07-17.86c3.92-2 7.62-3.87 11.08-5.61c22.64-11.38 35.11-17.65 35.11-27.82c0-9.91-12.24-16.5-20.34-20.86M211.11 88.38a13.91 13.91 0 0 1 12.47 9c1.95 5.55 1.81 10.42.21 12.94c0 0-.22-1-.36-1.44a14.85 14.85 0 0 0-6.44-8.59a11.35 11.35 0 0 0-8.94-1.47c-4.26 1.13-8.41 5-8.91 18.79c-5.16-10.47-2.31-18 .92-23c2.31-3.73 7.47-6.33 11.05-6.23m-17.5 375C192 479.24 175.2 479 170.09 478.59c-9.81-.82-21.66-4.69-33.13-8.43c-4.52-1.47-9.19-3-13.73-4.34c-13.2-3.89-30.12-6.74-43.72-9c-3.22-.55-6.27-1.06-9.05-1.55s-4.61-1.27-5.2-2.3c-1-1.65.38-5.25 1.93-9.41C69.27 438 72.11 430.34 72 421c0-3.91-1.47-8.3-2.84-12.56c-1.62-5-3.28-10.17-1.93-12.62c1.23-2.23 6.75-2.49 11.6-2.49h2.26c3.55 0 6.62.06 8.75-.53c6.51-1.81 14.86-6.92 17.81-13.88c.9-2.17 1.37-6.94 2-14c.37-4.12.74-8.37 1.22-10.58a3.55 3.55 0 0 1 2.11-2.55c1.65-.77 6.78-1.91 18.63 4.08c11.18 5.65 22.88 25.84 34.2 45.37c3.56 6.14 6.92 11.94 10.3 17.36c14.04 22.54 18.83 31.6 17.5 44.8Zm128.84-31.56a69 69 0 0 1-4.55 10.9a.58.58 0 0 1-1.08-.42a56.6 56.6 0 0 0 2.11-18.43c-.25-4.73-.4-7.59-2.66-8.51s-4.26.83-9.45 5.54c-1.1 1-2.36 2.14-3.78 3.4c-10.8 9.47-26.88 20.68-55.61 23.37c-16.84 1.59-27.59-4.63-30.92-8.14a2.16 2.16 0 0 0-3.07-.08a2.23 2.23 0 0 0-.51 2.29c2.12 6.84 1.2 12.26-.49 16.19c-.95 2.2-1.85 2.05-2-.34c-.25-4.64-1-9.88-3-14.19c-3.11-6.94-7-14.34-8.89-17.88v-.05c3.24-1.49 8.86-4.83 11.37-10.88s4.48-18-9.82-31.74c-6.28-6.05-22.1-17.16-36.06-27c-10.9-7.65-22.17-15.56-23.65-17.51c-4.49-5.89-6.37-9.3-6.94-19.65c.07-2.3.13-4.59.19-6.89l.27-2.49a.58.58 0 0 1 1.15 0a63 63 0 0 0 2 9.72c1.08 3.73 2.4 7.58 3.62 9.18c3.19 4.22 7.56 7.39 11.67 8.49a5.48 5.48 0 0 0 5-.72c2.93-2.33 2.65-7.6 2.19-16.34c-.47-9-1.11-21.34 1.85-34.55c5.62-25 10.91-32.51 17.61-42c.86-1.22 1.75-2.47 2.65-3.79c1.44-2.08 3-4.1 4.67-6.23c7.47-9.61 15.93-20.49 13.92-40.95c-.51-5.19-.76-8.83-.86-11.39a1 1 0 0 1 1.88-.59l.49.77l1.21 2c4.86 8 13.64 22.57 25.1 22.57a13.6 13.6 0 0 0 2.36-.21c23.39-3.93 51.9-30.25 52.17-30.51c3.12-3 2.84-6.14 1.64-7.91a5.18 5.18 0 0 0-6.45-1.72c-3.29 1.4-7.14 3.15-11.22 5c-13.82 6.27-37 16.75-42.25 14.34a23.1 23.1 0 0 1-6.32-5.13a1 1 0 0 1 1.14-1.65c5.59 2.29 9.55 1.45 14.2-.08l1-.34c9.37-3.09 14.2-4.77 30.76-12.08a97.6 97.6 0 0 1 16.26-5.93c4-1 6.42-1.63 7.71-4.34a6.65 6.65 0 0 0-.5-7.13c-1.53-1.87-4.07-2.57-7-1.9c-3.22.75-4.7 3-6.41 4.49c-2.4 2.05-5 4.16-17.19 8.65c-27 10-34.58 10.61-45.21 3.43c-9.84-6.69-15.15-13.23-15.15-16c0-2.13 5.45-5.7 8.71-7.84c1.33-.87 2.59-1.69 3.62-2.46c4.34-3.22 13-11.39 13.38-11.73c5.4-5.41 17.91-2.18 25 2.58a2.23 2.23 0 0 0 1.72.41a2.14 2.14 0 0 0 1.68-2.58c-4.2-17.46-.13-27.34 4-32.55a22.58 22.58 0 0 1 17.48-8.48c12.81 0 21.76 10 21.76 24.42c0 11-2.82 16.79-5.48 20.3a1.73 1.73 0 0 1-2.58.18a1.78 1.78 0 0 1-.24-2.2A24.6 24.6 0 0 0 290 114a16.58 16.58 0 0 0-16.84-16.67c-3.94 0-13.48 1.5-16.77 15.44a29.8 29.8 0 0 0-.34 11.07l.08.71c.9 7.38 15.3 12.51 27.23 15.51c11.36 2.85 13 6.22 8.84 19.63s3.11 26.23 5.7 29.57a78.3 78.3 0 0 1 8.31 12.47a94 94 0 0 1 6.62 16.48c2.17 6.79 4.05 12.65 10.63 21.22c11.07 14.4 17.66 48.64 15 78c-.21 2.41-.53 4.29-.77 5.67c-.43 2.53-.72 4.2.66 5.38s3.16.7 7.26-.63l3.43-1.09a109 109 0 0 1 12.58-2.8a2.15 2.15 0 0 0 1.59-1.16c3.43-6.91 3.85-15.22 4-22.47q0-1.31.06-2.79c.19-7.77.45-18.93-2.95-32a1 1 0 0 1 1.93-.64a93 93 0 0 1 6.66 25.55c2.55 22.58-1.9 32.09-1.94 32.17a1.61 1.61 0 0 0 .95 2.25a17.1 17.1 0 0 1 6.95 4.67c1.46 1.66.93 2.4-1.14 1.62a36.3 36.3 0 0 0-12.77-2.29c-10.4 0-18.09 4.95-21.51 9.19c-3.19 3.94-3.7 7.67-3.83 11.27l-.06.05c-7.48-.75-12.94 1.21-17.47 6.21l-.08.09c-6.26 7.75-4 24.63-1.29 38.48c1.28 6.45 5.59 25.52 1.73 37.68Zm96.1 10.07c-15.71 6.71-25.43 14.51-34 21.39c-5.65 4.53-11 8.81-17.28 12.14c-10.12 5.34-24.91 6.53-33.27-7.7c-2.37-4-.71-9.86 1.58-17.95c3.05-10.75 7.23-25.46 3.71-44.65c-.94-5.12-1.77-9.51-2.49-13.31C334 377 332.9 371.43 334 367c.63-2.45 3.43-3 5.87-3a21 21 0 0 1 2.63.19a29.5 29.5 0 0 0 7 12.1c5.7 5.86 13.63 8.83 23.56 8.85c2.1.17 25.94 1.55 36.54-22.4c1.46.18 3.65.7 4.3 2.3c1.28 3.19-.27 8.91-1.52 13.5c-.9 3.31-1.68 6.16-1.63 8.37c.31 16 11 22.78 25.83 32.16c1.79 1.13 3.66 2.31 5.55 3.54S445 425 445 426c-.52 4.79-20 13.16-26.45 15.91Z";
export const LINUX_FOOT_L = "M193.61 463.38C192 479.24 175.2 479 170.09 478.59c-9.81-.82-21.66-4.69-33.13-8.43c-4.52-1.47-9.19-3-13.73-4.34c-13.2-3.89-30.12-6.74-43.72-9c-3.22-.55-6.27-1.06-9.05-1.55s-4.61-1.27-5.2-2.3c-1-1.65.38-5.25 1.93-9.41C69.27 438 72.11 430.34 72 421c0-3.91-1.47-8.3-2.84-12.56c-1.62-5-3.28-10.17-1.93-12.62c1.23-2.23 6.75-2.49 11.6-2.49h2.26c3.55 0 6.62.06 8.75-.53c6.51-1.81 14.86-6.92 17.81-13.88c.9-2.17 1.37-6.94 2-14c.37-4.12.74-8.37 1.22-10.58a3.55 3.55 0 0 1 2.11-2.55c1.65-.77 6.78-1.91 18.63 4.08c11.18 5.65 22.88 25.84 34.2 45.37c3.56 6.14 6.92 11.94 10.3 17.36c14.04 22.54 18.83 31.6 17.5 44.8Z";
export const LINUX_FOOT_R = "M418.55 441.89c-15.71 6.71-25.43 14.51-34 21.39c-5.65 4.53-11 8.81-17.28 12.14c-10.12 5.34-24.91 6.53-33.27-7.7c-2.37-4-.71-9.86 1.58-17.95c3.05-10.75 7.23-25.46 3.71-44.65c-.94-5.12-1.77-9.51-2.49-13.31C334 377 332.9 371.43 334 367c.63-2.45 3.43-3 5.87-3a21 21 0 0 1 2.63.19a29.5 29.5 0 0 0 7 12.1c5.7 5.86 13.63 8.83 23.56 8.85c2.1.17 25.94 1.55 36.54-22.4c1.46.18 3.65.7 4.3 2.3c1.28 3.19-.27 8.91-1.52 13.5c-.9 3.31-1.68 6.16-1.63 8.37c.31 16 11 22.78 25.83 32.16c1.79 1.13 3.66 2.31 5.55 3.54S445 425 445 426c-.52 4.79-20 13.16-26.45 15.91Z";

/** 1:1 sculpted foot clip polygons and slightly inset body-cut polygons (3px overlap on the
 *  black ankle rim eliminates subpixel seams while keeping Tux's original variable-width toes). */
export const FL_CLIP = "0,342 126,342 162,376 206,424 214,455 214,512 0,512";
export const FL_CUT  = "0,354 118,354 156,386 198,430 206,458 206,512 0,512";
export const FR_CLIP = "312,368 338,386 400,382 416,350 512,350 512,512 312,512";
export const FR_CUT  = "322,378 342,394 396,390 412,360 512,360 512,512 322,512";
export const LINUX_HIP_BASE = "M188 438 Q260 470 336 438 L328 470 Q260 482 196 470 Z";

/** How much of its box each fills, to look as large as the icons beside it:
 *  four full panes read larger than an apple or penguin, which taper. */
const FILLS: Record<MachineSystem, number> = { windows: 0.8, macos: 1, linux: 1 };

/** Per-logo offline slash endpoints centered on each silhouette's optical visual centroid. */
const OFFLINE_SLASH: Record<MachineSystem, readonly [number, number, number, number]> = {
  windows: [3.0, 3.0, 21.0, 21.0],
  macos:   [3.5, 4.5, 20.5, 21.5],
  linux:   [3.7, 5.7, 20.7, 22.7],
};

function WindowsPanes({ first = 1 }: { first?: number }) {
  return (
    <>
      <rect x="1" y="1" width="10" height="10" rx="1.8" ry="1.8" opacity={first} />
      <rect x="13" y="1" width="10" height="10" rx="1.8" ry="1.8" />
      <rect x="13" y="13" width="10" height="10" rx="1.8" ry="1.8" />
      <rect x="1" y="13" width="10" height="10" rx="1.8" ry="1.8" />
    </>
  );
}

/** Tux with his feet turned by these angles: the body is cut away where a
 *  foot is, so it does not show through the foot's white. */
function WalkingTux({ left, right }: { left: number; right: number }) {
  const id = useId();
  const turnLeft = `rotate(${left} 192 436)`;
  const turnRight = `rotate(${right} 338 436)`;
  return (
    <>
      <defs>
        <clipPath id={`${id}-fl`}><polygon points={FL_CLIP} /></clipPath>
        <clipPath id={`${id}-fr`}><polygon points={FR_CLIP} /></clipPath>
        <mask id={`${id}-bm`} maskUnits="userSpaceOnUse" x="-40" y="-40" width="592" height="592">
          <rect x="-40" y="-40" width="592" height="592" fill="white" />
          <polygon points={FL_CUT} fill="black" />
          <polygon points={FR_CUT} fill="black" />
          <path d={LINUX_FOOT_L} fill="black" transform={turnLeft} />
          <path d={LINUX_FOOT_R} fill="black" transform={turnRight} />
        </mask>
      </defs>
      <g mask={`url(#${id}-bm)`}>
        <path d={LINUX_TUX} />
        <path d={LINUX_HIP_BASE} />
      </g>
      <g transform={turnLeft}><g clipPath={`url(#${id}-fl)`}><path d={LINUX_TUX} /></g></g>
      <g transform={turnRight}><g clipPath={`url(#${id}-fr)`}><path d={LINUX_TUX} /></g></g>
    </>
  );
}

interface Drawing {
  /** Side of the square it is drawn in. */
  box: number;
  rest: ReactNode;
  /** Steps of one swing there and back; thirty a second (lib/motion/while-seen.ts). */
  steps: number;
  /** The logo at a moment of its swing: 1 at one end, -1 at the other. */
  at: (swing: number) => ReactNode;
}

const DRAWINGS: Record<MachineSystem, Drawing> = {
  // One pane dims.
  windows: { box: 24, rest: <WindowsPanes />, steps: 45, at: (swing) => <WindowsPanes first={0.61 + 0.39 * swing} /> },
  // The leaf sways.
  macos: {
    box: 24,
    rest: <g transform={MAC_OPTICAL_TRANSFORM}><path d={MAC_BODY} /><path d={MAC_LEAF} /></g>,
    steps: 45,
    at: (swing) => (
      <g transform={MAC_OPTICAL_TRANSFORM}>
        <path d={MAC_BODY} />
        <path d={MAC_LEAF} transform={`rotate(${-12 * swing} 12.05 5.45)`} />
      </g>
    ),
  },
  // Tux walks on the spot.
  linux: {
    box: 512, rest: <path d={LINUX_TUX} />, steps: 33,
    at: (swing) => <WalkingTux left={6 - 12 * swing} right={-6 - 12 * swing} />,
  },
};

/** Least room around the logo, in px: a swinging leaf or foot leaves its box. */
const BLEED = 3;
/** A drawing's width is a multiple of this: whole display pixels at 125, 150
 *  and 175 % scaling. On half a pixel every other drawing would be blurred. */
const WHOLE = 4;

/** The logo in motion. A part that moves inside an svg is laid out and
 *  painted by the page at every step, so each position is drawn once, side by
 *  side, and a strip of them moves behind a window one drawing wide, which
 *  the compositor does alone. The first drawing is the logo at rest: it
 *  stands while nothing may move. */
function MovingLogo({ system, size, drawn }: { system: MachineSystem; size: number; drawn: number }) {
  const view = useRef<HTMLSpanElement>(null);
  const { box, rest, steps, at } = DRAWINGS[system];
  const cell = Math.ceil((size + 2 * BLEED) / WHOLE) * WHOLE;
  const room = (cell - size) / 2;
  // There and back pass the same positions.
  const positions = Math.ceil(steps / 2);
  useLayoutEffect(() => {
    const seen = view.current;
    if (!seen) return;
    return moveWhileSeen(seen, () => [{
      target: seen.firstElementChild!,
      keyframes: Array.from({ length: steps + 1 }, (_, step) => {
        const moment = step % steps;
        return { transform: `translateX(${-(1 + Math.min(moment, steps - 1 - moment)) * cell}px)` };
      }),
      steps,
    }]);
  }, [cell, steps]);
  const place = room + (size - drawn) / 2;
  const drawings = [rest, ...Array.from({ length: positions }, (_, index) => at(Math.cos((2 * Math.PI * (index + 0.5)) / steps)))];
  return (
    <span ref={view} style={{ position: "absolute", inset: -room, overflow: "hidden" }}>
      <span style={{ display: "block", width: drawings.length * cell, height: cell }}>
        <svg width={drawings.length * cell} height={cell} fill="currentColor" aria-hidden="true" style={{ display: "block" }}>
          {drawings.map((drawing, index) => (
            <g key={index} transform={`translate(${index * cell + place} ${place}) scale(${drawn / box})`}>{drawing}</g>
          ))}
        </svg>
      </span>
    </span>
  );
}

export function SystemLogo({
  system,
  size = 16,
  offline = false,
  running = false,
  className,
}: {
  system: MachineSystem;
  size?: number;
  /** Dim the glyph and cut an optically centered diagonal slash through it via an SVG mask. */
  offline?: boolean;
  /** Play this platform's monochrome running micro-animation. */
  running?: boolean;
  className?: string;
}) {
  const id = useId();
  // The same whole pixels left on each side: on half a pixel its edges blur.
  const drawn = size - 2 * Math.round(size * (1 - FILLS[system]) / 2);

  if (offline) {
    const scale = drawn / size;
    const offset = (24 - 24 * scale) / 2;
    const [x1, y1, x2, y2] = OFFLINE_SLASH[system];
    return (
      <span className={className} data-machine-system={system}
        style={{ display: "inline-flex", width: size, height: size, alignItems: "center", justifyContent: "center" }}>
        <svg viewBox="0 0 24 24" width={size} height={size} aria-hidden="true" style={{ overflow: "visible" }}>
          <defs>
            <mask id={`${id}-off`} maskUnits="userSpaceOnUse" x="-2" y="-2" width="28" height="28">
              <rect x="-2" y="-2" width="28" height="28" fill="white" />
              <line x1={x1} y1={y1} x2={x2} y2={y2} stroke="black" strokeWidth="3.8" strokeLinecap="round" />
            </mask>
          </defs>
          <g mask={`url(#${id}-off)`} transform={`translate(${offset} ${offset}) scale(${scale})`} fill="currentColor" opacity="0.42">
            {system === "windows" ? (
              <WindowsPanes />
            ) : system === "macos" ? (
              <g transform={MAC_OPTICAL_TRANSFORM}>
                <path d={MAC_BODY + MAC_LEAF} fillRule="evenodd" />
              </g>
            ) : (
              <g transform="scale(0.046875)">
                <path d={LINUX_TUX} />
              </g>
            )}
          </g>
          <line x1={x1} y1={y1} x2={x2} y2={y2} stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" opacity="0.82" />
        </svg>
      </span>
    );
  }

  const { box, rest } = DRAWINGS[system];
  return (
    <span className={className} data-machine-system={system}
      style={{ position: "relative", display: "inline-flex", width: size, height: size, alignItems: "center", justifyContent: "center" }}>
      {running ? <MovingLogo system={system} size={size} drawn={drawn} /> : (
        <svg viewBox={`0 0 ${box} ${box}`} width={drawn} height={drawn} fill="currentColor" aria-hidden="true" style={{ overflow: "visible" }}>{rest}</svg>
      )}
    </span>
  );
}
