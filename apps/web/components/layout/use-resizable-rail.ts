"use client";

import { useCallback, useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore } from "react";
import type { CSSProperties, KeyboardEvent as ReactKeyboardEvent, PointerEvent as ReactPointerEvent } from "react";
import { usePhoneViewport } from "../../lib/layout/phone.ts";
import { translateText } from "../../lib/i18n/index.ts";
import { removeLocal, writeLocal } from "../../lib/storage/local-storage.ts";
import { onViewportMotionSettle, setRailSizing, setRailTransitioning } from "../../lib/tabs/canvas/rail-motion.ts";
import { acquireDragShield } from "../../lib/ui/drag-shield.ts";

// --rail-collapsed-w in app/styles/design/layout.css, from the same parts:
// a square row (--ui-list-h), the card's padding (--rail-card-pad) and the
// shell's gutter on either side.
const COLLAPSED_RAIL_WIDTH = 30 + 2 * 8 + 2 * 8;
// The rail moves the whole centre column, so the curve starts from rest:
// one that front-loads the travel puts a third of it into the first frame.
export const RAIL_MOVE_MS = 200;
export const RAIL_EASING = "cubic-bezier(0.4, 0, 0.2, 1)";
// A floating rail moves nothing but itself, so it sets out at once.
export const RAIL_FLOATING_EASING = "cubic-bezier(0, 0, 0.2, 1)";
// What only the open rail shows is gone before the edge arrives.
const RAIL_FADE_MS = 150;
const DOCKED_PACE = { duration: RAIL_MOVE_MS, easing: RAIL_EASING };
const FLOATING_PACE = { duration: RAIL_MOVE_MS, easing: RAIL_FLOATING_EASING };
// A move whose width does not report its end settles after this.
const SETTLE_FALLBACK_MS = RAIL_MOVE_MS + 120;
const KEYBOARD_STEP = 24;
// Magnetic detent thresholds: a drag pulls onto a snap width within
// SNAP_ENTER_REACH and holds there until the pointer pulls past
// SNAP_EXIT_REACH, so passing a snap point feels distinct without jitter.
export const SNAP_ENTER_REACH = 14;
export const SNAP_EXIT_REACH = 24;

export interface SnapOptions {
  /** Snap point currently held by the active drag, if any. */
  held?: number | null;
  /** Raw pointer width from the previous move event, to catch fast drags
   *  that cross a snap point in a single frame. */
  previousWidth?: number | null;
  /** Capture radius when approaching a snap point. */
  enterReach?: number;
  /** Breakout radius once latched onto a snap point. */
  exitReach?: number;
}

export interface SnapResult {
  width: number;
  snapped: number | null;
}

/** Resolves a drag's raw `width` against `snaps` with asymmetric entry/exit
 *  hysteresis. Once latched onto a snap point (`held`), the rail stays there
 *  until the pointer pulls past `exitReach`. Fast moves that cross a snap
 *  point between `previousWidth` and `width` still catch it while within
 *  `exitReach`. */
export function resolveSnapWidth(
  width: number,
  snaps: readonly number[],
  {
    held = null,
    previousWidth = null,
    enterReach = SNAP_ENTER_REACH,
    exitReach = SNAP_EXIT_REACH,
  }: SnapOptions = {},
): SnapResult {
  if (held !== null && snaps.includes(held)) {
    const heldOff = Math.abs(width - held);
    if (heldOff <= exitReach) {
      let bestSnap = held;
      let bestOff = heldOff;
      for (const snap of snaps) {
        if (snap === held) continue;
        const off = Math.abs(width - snap);
        if (off <= enterReach && off < bestOff) {
          bestSnap = snap;
          bestOff = off;
        }
      }
      return { width: bestSnap, snapped: bestSnap };
    }
  }

  let bestSnap: number | null = null;
  let bestOff = Number.POSITIVE_INFINITY;
  for (const snap of snaps) {
    const off = Math.abs(width - snap);
    const crossed = previousWidth !== null
      && ((previousWidth < snap && width > snap) || (previousWidth > snap && width < snap));
    const catches = off <= enterReach || (crossed && off <= exitReach);
    if (catches && off < bestOff) {
      bestSnap = snap;
      bestOff = off;
    }
  }
  return bestSnap !== null ? { width: bestSnap, snapped: bestSnap } : { width, snapped: null };
}

/** Where a drag at `width` rests: on the nearest snap width within `reach`,
 *  and where it is everywhere else. */
export function snapWidth(width: number, snaps: readonly number[], reach = SNAP_ENTER_REACH): number {
  return resolveSnapWidth(width, snaps, { enterReach: reach, exitReach: reach }).width;
}
// The way back to the default width. It is walked a frame at a time like a
// drag: a transition would move the rail's edge alone, while everything
// inside, laid out at --rail-open-w, jumped to the new width at once.
const RESET_MS = 280;
const easeOut = (t: number) => 1 - Math.pow(1 - t, 3);
// At or below this the rail floats over the page (styles/base/layout.css),
// so its width takes nothing from the centre column.
const FLOATING_WINDOW_WIDTH = 900;
const MIN_CENTER_WIDTH_DESKTOP = 420;
const MIN_CENTER_WIDTH_COMPACT = 360;
const COMPACT_CENTER_BREAKPOINT = 1200;

export type RailSide = "left" | "right";

export interface CoordinatedRailInput {
  open: boolean;
  width: number;
  minWidth: number;
  maxWidth: number;
  maxWindowShare?: number;
}

/** Minimum width reserved for `.center-col` when both rails sit in desktop flow. */
export function minCenterWidthFor(windowWidth: number): number {
  return windowWidth < COMPACT_CENTER_BREAKPOINT ? MIN_CENTER_WIDTH_COMPACT : MIN_CENTER_WIDTH_DESKTOP;
}

/** Computes the effective displayed width and upper resize cap for one rail,
 *  enforcing tablet floating-rail viewport bounds (`<= 900px`) and reserving
 *  `minCenterWidthFor(windowWidth)` between simultaneous wide desktop rails
 *  (`> 900px`) without mutating stored width preferences. */
export function computeRailLimits(
  self: CoordinatedRailInput,
  other: CoordinatedRailInput | null,
  windowWidth: number | null,
): { limit: number; shownWidth: number } {
  const ownWidth = Math.max(self.minWidth, Math.min(self.maxWidth, self.width));
  if (windowWidth === null || windowWidth <= 0) {
    return { limit: self.maxWidth, shownWidth: ownWidth };
  }
  if (windowWidth <= FLOATING_WINDOW_WIDTH) {
    const floatingCap = Math.max(self.minWidth, Math.min(self.maxWidth, windowWidth - COLLAPSED_RAIL_WIDTH));
    return { limit: floatingCap, shownWidth: Math.min(ownWidth, floatingCap) };
  }
  const shareCap = self.maxWindowShare
    ? Math.max(self.minWidth, Math.min(self.maxWidth, Math.round(windowWidth * self.maxWindowShare)))
    : self.maxWidth;
  const selfWant = Math.min(ownWidth, shareCap);
  if (!other) {
    return { limit: shareCap, shownWidth: selfWant };
  }
  const available = windowWidth - minCenterWidthFor(windowWidth);
  if (!other.open) {
    const desktopCap = Math.max(self.minWidth, Math.min(shareCap, available - COLLAPSED_RAIL_WIDTH));
    return { limit: desktopCap, shownWidth: Math.min(selfWant, desktopCap) };
  }
  const otherShareCap = other.maxWindowShare
    ? Math.max(other.minWidth, Math.min(other.maxWidth, Math.round(windowWidth * other.maxWindowShare)))
    : other.maxWidth;
  const otherWant = Math.min(Math.max(other.minWidth, Math.min(other.maxWidth, other.width)), otherShareCap);
  if (!self.open) {
    const desktopCap = Math.max(self.minWidth, Math.min(shareCap, available - otherWant));
    return { limit: desktopCap, shownWidth: Math.min(selfWant, desktopCap) };
  }
  if (selfWant + otherWant <= available) {
    const desktopCap = Math.max(self.minWidth, Math.min(shareCap, available - otherWant));
    return { limit: desktopCap, shownWidth: selfWant };
  }
  const spare = Math.max(0, available - self.minWidth - other.minWidth);
  const selfExtra = Math.max(0, selfWant - self.minWidth);
  const otherExtra = Math.max(0, otherWant - other.minWidth);
  const totalExtra = selfExtra + otherExtra;
  const compressedSelf = totalExtra > 0
    ? self.minWidth + Math.floor((spare * selfExtra) / totalExtra)
    : self.minWidth;
  const compressedOther = totalExtra > 0
    ? other.minWidth + Math.floor((spare * otherExtra) / totalExtra)
    : other.minWidth;
  const clampedSelf = Math.min(shareCap, Math.max(self.minWidth, compressedSelf));
  const desktopCap = Math.max(self.minWidth, Math.min(shareCap, available - compressedOther));
  return { limit: Math.min(shareCap, Math.max(clampedSelf, desktopCap)), shownWidth: clampedSelf };
}

const railRegistry: Partial<Record<RailSide, CoordinatedRailInput>> = {};
const railListeners = new Set<() => void>();
const NOOP_SUBSCRIBE = () => () => {};

function subscribeRails(listener: () => void) {
  railListeners.add(listener);
  return () => { railListeners.delete(listener); };
}

function railEntryEqual(a: CoordinatedRailInput | undefined, b: CoordinatedRailInput | undefined): boolean {
  if (a === b) return true;
  if (!a || !b) return false;
  return a.open === b.open
    && a.width === b.width
    && a.minWidth === b.minWidth
    && a.maxWidth === b.maxWidth
    && a.maxWindowShare === b.maxWindowShare;
}

function publishRail(side: RailSide, entry: CoordinatedRailInput | null) {
  const prev = railRegistry[side];
  if (entry === null) {
    if (prev === undefined) return;
    delete railRegistry[side];
  } else {
    if (railEntryEqual(prev, entry)) return;
    railRegistry[side] = entry;
  }
  for (const listener of railListeners) listener();
}

/** Puts the rail's open-only parts (`.rail-open-only`, outermost ones) out
 *  of reach or back, on the elements themselves: `data-rail-hidden` skips
 *  their contents (styles/base/layout.css). On a phone they are `inert`
 *  instead: a finger drags the closed drawer in with its contents drawn. */
function setOpenOnlyHidden(shell: HTMLElement | null, hidden: boolean, phone: boolean) {
  if (!shell) return;
  for (const part of shell.querySelectorAll<HTMLElement>(".rail-open-only")) {
    // An inner part goes with its outer one.
    if (part.parentElement?.closest(".rail-open-only")) continue;
    for (const [name, on] of [["data-rail-hidden", hidden && !phone], ["inert", hidden && phone]] as const) {
      if (part.hasAttribute(name) === on) continue;
      if (on) part.setAttribute(name, "");
      else part.removeAttribute(name);
    }
  }
}

interface ResizableRailOptions {
  open: boolean;
  minWidth: number;
  maxWidth: number;
  defaultWidth: number;
  direction: 1 | -1;
  /** Keeps the width in this browser, lets the arrow keys resize the handle,
   *  and gives the handle its way back to the default: a double-click or
   *  Enter, and a drag snapping to it. */
  storageKey?: string;
  /** The most of the window the rail may show. It limits what is drawn, not
   *  what is stored, so widening the window brings a stored width back. */
  maxWindowShare?: number;
  /** Widths a drag rests on as it passes them, with a storage key. The
   *  default width alone when not given. */
  snapWidths?: readonly number[];
  /** Closes the rail: called by a drag that goes COLLAPSE_PAST_PX past the
   *  narrowest width. The width from before the drag is what it opens to. */
  onCollapse?: () => void;
  /** Identifies this rail to coordinate dual-rail width limits with the opposite side. */
  railId?: RailSide;
  /** False while a persistent rail is hidden off-route so it does not claim desktop width. */
  active?: boolean;
}

const COLLAPSE_PAST_PX = 60;

function readStoredWidth(storageKey: string): number | null {
  try {
    const stored = Number(window.localStorage.getItem(storageKey));
    return Number.isFinite(stored) && stored > 0 ? stored : null;
  } catch {
    return null;
  }
}

/** A rail at its default width stores nothing, so it follows the default if
 *  that ever changes. */
function storeWidth(storageKey: string, width: number, defaultWidth: number) {
  if (width === defaultWidth) removeLocal(storageKey);
  else writeLocal(storageKey, String(width));
}

/** The rail's width, its resize handle, and when a close has settled.
 *
 *  Opening and closing change only the shell's width, in the click's
 *  frame, and the rail's `.collapsed` class, which the rails set from
 *  `open` in the same render. Nothing inside the rail mounts, unmounts or
 *  changes its display on either move (styles/base/layout.css, "Opening
 *  and closing"): what only the open rail shows stays mounted at the open
 *  width and fades, what both states show stays put or moves with the
 *  card's edge on the width's own duration and curve, which the shell
 *  passes down as --rail-move-duration and --rail-move-easing; fades take
 *  --rail-fade-duration on the same curve. */
export function useResizableRail({
  open,
  minWidth,
  maxWidth,
  defaultWidth,
  direction,
  storageKey,
  maxWindowShare,
  snapWidths,
  onCollapse,
  railId,
  active = true,
}: ResizableRailOptions) {
  const collapseRef = useRef(onCollapse);
  const snaps = snapWidths ?? [defaultWidth];
  const snapsRef = useRef(snaps);
  useLayoutEffect(() => {
    collapseRef.current = onCollapse;
    snapsRef.current = snaps;
  });
  const [width, setWidth] = useState(() => {
    if (!storageKey || typeof window === "undefined") return defaultWidth;
    const stored = readStoredWidth(storageKey);
    return stored !== null ? Math.max(minWidth, Math.min(maxWidth, stored)) : defaultWidth;
  });
  const widthRef = useRef(width);
  useLayoutEffect(() => {
    widthRef.current = width;
  }, [width]);
  const trackWindowWidth = Boolean(maxWindowShare || railId);
  const [windowWidth, setWindowWidth] = useState<number | null>(() =>
    trackWindowWidth && typeof window !== "undefined" && typeof window.innerWidth === "number" && window.innerWidth > 0
      ? window.innerWidth
      : null,
  );
  const latestWindowWidthRef = useRef<number | null>(windowWidth);
  const oppositeSide: RailSide | null = railId === "left" ? "right" : railId === "right" ? "left" : null;
  const oppositeRail = useSyncExternalStore(
    railId ? subscribeRails : NOOP_SUBSCRIBE,
    () => (oppositeSide ? (railRegistry[oppositeSide] ?? null) : null),
    () => null,
  );
  useLayoutEffect(() => {
    if (!railId) return;
    if (!active) {
      publishRail(railId, null);
      return;
    }
    publishRail(railId, { open, width, minWidth, maxWidth, maxWindowShare });
  }, [railId, active, open, width, minWidth, maxWidth, maxWindowShare]);
  useLayoutEffect(() => {
    if (!railId) return;
    return () => publishRail(railId, null);
  }, [railId]);
  const { limit, shownWidth } = computeRailLimits(
    { open, width, minWidth, maxWidth, maxWindowShare },
    active ? oppositeRail : null,
    windowWidth,
  );
  const limitRef = useRef(limit);
  const specRef = useRef<CoordinatedRailInput>({ open, width, minWidth, maxWidth, maxWindowShare });
  const oppositeRef = useRef<CoordinatedRailInput | null>(active ? oppositeRail : null);
  const renderedWindowStateRef = useRef({
    shownWidth,
    floating: windowWidth !== null && windowWidth <= FLOATING_WINDOW_WIDTH,
  });
  useLayoutEffect(() => {
    const spec: CoordinatedRailInput = { open, width, minWidth, maxWidth, maxWindowShare };
    const opp = active ? oppositeRail : null;
    specRef.current = spec;
    oppositeRef.current = opp;
    const renderedFloating = windowWidth !== null && windowWidth <= FLOATING_WINDOW_WIDTH;
    renderedWindowStateRef.current = { shownWidth, floating: renderedFloating };
    if (!trackWindowWidth) {
      limitRef.current = limit;
      return;
    }
    const latest = latestWindowWidthRef.current;
    if (latest === windowWidth) {
      limitRef.current = limit;
      return;
    }
    const latestLimits = computeRailLimits(spec, opp, latest);
    limitRef.current = latestLimits.limit;
    const latestFloating = latest !== null && latest <= FLOATING_WINDOW_WIDTH;
    if (latestLimits.shownWidth !== shownWidth || latestFloating !== renderedFloating) {
      setWindowWidth((prev) => (prev === latest ? prev : latest));
    }
  }, [trackWindowWidth, open, width, minWidth, maxWidth, maxWindowShare, active, oppositeRail, limit, shownWidth, windowWidth]);
  useLayoutEffect(() => {
    if (!trackWindowWidth) return;
    const read = () => {
      const next = typeof window.innerWidth === "number" && window.innerWidth > 0 ? window.innerWidth : null;
      latestWindowWidthRef.current = next;
      const nextLimits = computeRailLimits(specRef.current, oppositeRef.current, next);
      limitRef.current = nextLimits.limit;
      const nextFloating = next !== null && next <= FLOATING_WINDOW_WIDTH;
      const rendered = renderedWindowStateRef.current;
      // Only re-render Sidebar/RightSidebar during window resize when the
      // visible rail width actually clamps/unclamps or crosses the 900px
      // floating breakpoint; limitRef stays live for pointer drags, and
      // aria-valuemax syncs once post-paint when resize settles.
      if (nextLimits.shownWidth !== rendered.shownWidth || nextFloating !== rendered.floating) {
        setWindowWidth((prev) => (prev === next ? prev : next));
      }
    };
    read();
    window.addEventListener("resize", read, { passive: true });
    const offSettle = onViewportMotionSettle(() => {
      const settled = latestWindowWidthRef.current;
      setWindowWidth((prev) => (prev === settled ? prev : settled));
    });
    return () => {
      offSettle();
      window.removeEventListener("resize", read);
    };
  }, [trackWindowWidth]);
  useLayoutEffect(() => {
    if (!storageKey) return;
    const stored = readStoredWidth(storageKey);
    if (stored !== null) {
      const clamped = Math.max(minWidth, Math.min(maxWidth, stored));
      if (clamped !== widthRef.current) setWidth(clamped);
    }
  }, [storageKey, minWidth, maxWidth]);
  const [resizing, setResizing] = useState(false);
  // Closed, and the close has arrived: false from the render that opens,
  // true once a close's width has settled (its transitionend, or the timer
  // behind it). Nothing visible keys on it; it is for what may change only
  // once the rail is at rest collapsed (the narrow layout's flow and drawer
  // shadow, the left sidebar's scroll position, paused animations).
  const [closedSettled, setClosedSettled] = useState(!open);
  if (open && closedSettled) setClosedSettled(false);
  // A close before the rail's first frame has been drawn is no move: it is
  // the mount restoring a stored closed rail (the left sidebar, under
  // html[data-sidebar-closed]), and nothing has been seen open.
  const drawn = useRef(false);
  useEffect(() => {
    const id = window.requestAnimationFrame(() => { drawn.current = true; });
    return () => window.cancelAnimationFrame(id);
  }, []);
  if (!open && !closedSettled && !drawn.current) setClosedSettled(true);
  // What only the open rail shows is unreachable (no pointer, no focus, out
  // of the accessibility tree) from a close's settle to the next opening
  // click. The hook writes that on the parts directly. Their contents are
  // skipped (content-visibility), which no child inherits: about 0.5 ms each
  // way for the conversation list. `inert` restyled its 900 elements, 14 ms
  // in the frame after a close and after an open (as `pointer-events` and
  // `visibility` did, traced). A phone's drawer is `inert` instead, and
  // until an open has settled, so that restyle lands after the move.
  // Hidden by opacity alone, the parts change no inherited property on a
  // move (styles/base/layout.css).
  const shellRef = useRef<HTMLDivElement | null>(null);
  const hidden = useRef(false);
  const phone = usePhoneViewport();
  const settleClose = useCallback(() => setClosedSettled(true), []);
  useEffect(() => {
    if (open || closedSettled) return;
    // transitionend settles it; the timer covers a rail whose width did
    // not change or whose transition was cut short.
    const timer = window.setTimeout(settleClose, SETTLE_FALLBACK_MS);
    return () => window.clearTimeout(timer);
  }, [open, closedSettled, settleClose]);
  // A closed mount (a stored closed rail) starts hidden, and a part that
  // mounts while the rail is at rest closed (a first favourite) is hidden
  // with it. Opening brings them back before its first frame is drawn.
  useLayoutEffect(() => {
    if (closedSettled) hidden.current = true;
    if (!hidden.current) return;
    if (open && !phone) hidden.current = false;
    setOpenOnlyHidden(shellRef.current, hidden.current, phone);
  });
  useEffect(() => {
    if (!open || !phone || !hidden.current) return;
    const timer = window.setTimeout(() => {
      hidden.current = false;
      setOpenOnlyHidden(shellRef.current, false, phone);
    }, SETTLE_FALLBACK_MS);
    return () => window.clearTimeout(timer);
  }, [open, phone]);
  const dragRef = useRef<{
    startX: number;
    startWidth: number;
    lastRawWidth: number;
    snappedWidth: number | null;
  } | null>(null);
  const handleRef = useRef<HTMLDivElement | null>(null);
  const dragRafRef = useRef(0);
  const liveWidthRef = useRef(shownWidth);
  const snappedRef = useRef(false);
  const [snappedState, setSnappedState] = useState(false);
  const [gliding, setGliding] = useState(false);
  const glide = useRef(0);
  const [motionToken] = useState(() => Symbol("rail-sizing"));
  const [transitionToken] = useState(() => Symbol("rail-transition"));
  const transitionTimerRef = useRef<number | null>(null);
  const prevOpenRef = useRef(open);
  const stopTransitioning = useCallback(() => {
    if (transitionTimerRef.current !== null) {
      window.clearTimeout(transitionTimerRef.current);
      transitionTimerRef.current = null;
    }
    setRailTransitioning(transitionToken, false);
  }, [transitionToken]);
  // Signal rail open/close transitions synchronously on Frame 0 (before paint)
  // rather than waiting for the browser's late `transitionrun` event, so
  // `#chatArea[data-width-settling]` and observer gates engage before Frame 0 layout.
  useLayoutEffect(() => {
    if (prevOpenRef.current === open) return;
    prevOpenRef.current = open;
    if (!drawn.current) return;
    setRailTransitioning(transitionToken, true);
    if (transitionTimerRef.current !== null) {
      window.clearTimeout(transitionTimerRef.current);
    }
    transitionTimerRef.current = window.setTimeout(stopTransitioning, SETTLE_FALLBACK_MS);
  }, [open, transitionToken, stopTransitioning]);
  const cancelDragRaf = useCallback(() => {
    if (!dragRafRef.current) return;
    window.cancelAnimationFrame(dragRafRef.current);
    dragRafRef.current = 0;
  }, []);
  const stopGlide = useCallback(() => {
    if (!glide.current) return;
    window.cancelAnimationFrame(glide.current);
    glide.current = 0;
    if (!dragRef.current) setRailSizing(motionToken, false);
    setGliding(false);
  }, [motionToken]);

  const setHandleSnapped = useCallback((next: boolean) => {
    snappedRef.current = next;
    const handle = handleRef.current;
    if (handle && typeof handle.setAttribute === "function") {
      if (next) handle.setAttribute("data-snapped", "");
      else handle.removeAttribute("data-snapped");
    }
    // Keep zero mid-drag React re-renders when shellRef is mounted; still
    // mirror into state in headless hook tests (no mounted shellRef) and
    // unconditionally clear state on exit.
    if (!shellRef.current || !next) {
      setSnappedState((prev) => (prev === next ? prev : next));
    }
  }, []);

  const dragShieldReleaseRef = useRef<(() => void) | null>(null);
  const releaseDragShield = useCallback(() => {
    dragShieldReleaseRef.current?.();
    dragShieldReleaseRef.current = null;
  }, []);

  useEffect(() => () => {
    dragRef.current = null;
    releaseDragShield();
    stopGlide();
    stopTransitioning();
    cancelDragRaf();
    setRailSizing(motionToken, false);
    snappedRef.current = false;
    handleRef.current?.removeAttribute?.("data-snapped");
  }, [releaseDragShield, stopGlide, stopTransitioning, cancelDragRaf, motionToken]);

  useLayoutEffect(() => {
    if (!resizing) {
      snappedRef.current = false;
      handleRef.current?.removeAttribute?.("data-snapped");
    }
  }, [resizing]);

  const applyLiveWidth = useCallback((w: number, snapped: boolean, syncAria = false) => {
    const shell = shellRef.current;
    if (shell) shell.style.width = `${w}px`;
    if (syncAria) {
      const handle = handleRef.current;
      if (handle && typeof handle.setAttribute === "function" && storageKey) {
        handle.setAttribute("aria-valuenow", String(w));
      }
    }
    setHandleSnapped(snapped);
  }, [storageKey, setHandleSnapped]);

  const onPointerDown = useCallback(
    (event: ReactPointerEvent<HTMLDivElement>) => {
      // The handle stays mounted in both states; only the open rail resizes.
      if (event.button !== 0 || !open) return;
      event.preventDefault();
      event.currentTarget.setPointerCapture(event.pointerId);
      releaseDragShield();
      dragShieldReleaseRef.current = acquireDragShield("col-resize");
      stopGlide();
      stopTransitioning();
      cancelDragRaf();
      handleRef.current = event.currentTarget;
      liveWidthRef.current = shownWidth;
      const initialSnap = storageKey && snapsRef.current.includes(shownWidth) ? shownWidth : null;
      dragRef.current = {
        startX: event.clientX,
        startWidth: shownWidth,
        lastRawWidth: shownWidth,
        snappedWidth: initialSnap,
      };
      // Signal active sizing before the first width frame so the chat viewport
      // enables data-width-settling and off-screen work pauses on frame 0.
      setRailSizing(motionToken, true);
      // Never light up the blue snap indicator on bare pointerdown before dragging.
      setHandleSnapped(false);
      setResizing(true);
    },
    [shownWidth, open, storageKey, releaseDragShield, stopGlide, stopTransitioning, cancelDragRaf, setHandleSnapped, motionToken],
  );

  const finishResize = useCallback(() => {
    cancelDragRaf();
    releaseDragShield();
    const wasDragging = dragRef.current !== null;
    dragRef.current = null;
    const finalWidth = shellRef.current ? liveWidthRef.current : widthRef.current;
    if (wasDragging) {
      if (shellRef.current) {
        applyLiveWidth(finalWidth, false, true);
        widthRef.current = finalWidth;
        setWidth(finalWidth);
      } else {
        setHandleSnapped(false);
      }
      if (storageKey) storeWidth(storageKey, finalWidth, defaultWidth);
    } else {
      setHandleSnapped(false);
    }
    setRailSizing(motionToken, false);
    setResizing(false);
  }, [storageKey, defaultWidth, cancelDragRaf, releaseDragShield, applyLiveWidth, setHandleSnapped, motionToken]);

  const resetWidth = useCallback(() => {
    if (!storageKey || !open) return;
    storeWidth(storageKey, defaultWidth, defaultWidth);
    stopGlide();
    cancelDragRaf();
    setHandleSnapped(false);
    const from = Math.min(widthRef.current, limitRef.current);
    const still = typeof window.matchMedia === "function" && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    if (still || Math.abs(from - defaultWidth) < 2) {
      liveWidthRef.current = defaultWidth;
      setWidth(defaultWidth);
      return;
    }
    const started = performance.now();
    setRailSizing(motionToken, true);
    setGliding(true);
    const step = () => {
      const progress = Math.min(1, (performance.now() - started) / RESET_MS);
      const next = Math.round(from + (defaultWidth - from) * easeOut(progress));
      liveWidthRef.current = next;
      if (shellRef.current) {
        applyLiveWidth(next, false, progress >= 1);
      } else {
        setWidth(next);
      }
      if (progress < 1) { glide.current = window.requestAnimationFrame(step); return; }
      glide.current = 0;
      widthRef.current = defaultWidth;
      setRailSizing(motionToken, false);
      setWidth(defaultWidth);
      setGliding(false);
    };
    glide.current = window.requestAnimationFrame(step);
  }, [defaultWidth, open, stopGlide, cancelDragRaf, applyLiveWidth, setHandleSnapped, storageKey, motionToken]);

  const onKeyDown = useCallback(
    (event: ReactKeyboardEvent<HTMLDivElement>) => {
      if (event.key === "Enter") {
        event.preventDefault();
        resetWidth();
        return;
      }
      if (!storageKey || !open || (event.key !== "ArrowLeft" && event.key !== "ArrowRight")) return;
      event.preventDefault();
      stopGlide();
      const moved = (event.key === "ArrowRight" ? KEYBOARD_STEP : -KEYBOARD_STEP) * direction;
      const next = Math.max(minWidth, Math.min(limitRef.current, Math.min(widthRef.current, limitRef.current) + moved));
      setWidth(next);
      storeWidth(storageKey, next, defaultWidth);
    },
    [defaultWidth, direction, minWidth, open, resetWidth, stopGlide, storageKey],
  );

  // A close ends a drag: the width is no longer the handle's.
  useEffect(() => {
    if (!open && resizing) finishResize();
  }, [open, resizing, finishResize]);

  useEffect(() => {
    if (!resizing) return;
    window.addEventListener("pointerup", finishResize);
    window.addEventListener("pointercancel", finishResize);
    window.addEventListener("blur", finishResize);
    return () => {
      window.removeEventListener("pointerup", finishResize);
      window.removeEventListener("pointercancel", finishResize);
      window.removeEventListener("blur", finishResize);
    };
  }, [resizing, finishResize]);

  const onPointerMove = useCallback(
    (event: ReactPointerEvent<HTMLDivElement>) => {
      const drag = dragRef.current;
      if (!drag) return;
      if (event.buttons === 0) {
        finishResize();
        return;
      }
      const moved = drag.startWidth + (event.clientX - drag.startX) * direction;
      if (collapseRef.current && moved < minWidth - COLLAPSE_PAST_PX) {
        cancelDragRaf();
        releaseDragShield();
        dragRef.current = null;
        liveWidthRef.current = drag.startWidth;
        if (shellRef.current) applyLiveWidth(drag.startWidth, false, true);
        else setHandleSnapped(false);
        setRailSizing(motionToken, false);
        setResizing(false);
        setWidth(drag.startWidth);
        collapseRef.current();
        return;
      }
      const currentLimit = limitRef.current;
      let next = moved;
      let snappedTo: number | null = null;
      if (storageKey) {
        const reachableSnaps = snapsRef.current.filter((snap) => snap >= minWidth && snap <= currentLimit);
        const resolved = resolveSnapWidth(moved, reachableSnaps, {
          held: drag.snappedWidth,
          previousWidth: drag.lastRawWidth,
        });
        next = resolved.width;
        snappedTo = resolved.snapped;
      }
      const clamped = Math.max(minWidth, Math.min(currentLimit, next));
      if (storageKey && snappedTo === null && clamped === currentLimit && snapsRef.current.includes(currentLimit)) {
        snappedTo = currentLimit;
      } else if (snappedTo !== null && clamped !== snappedTo) {
        snappedTo = null;
      }
      drag.lastRawWidth = moved;
      drag.snappedWidth = snappedTo;
      liveWidthRef.current = clamped;
      if (!shellRef.current) {
        setWidth(clamped);
        setHandleSnapped(snappedTo !== null);
        return;
      }
      if (!dragRafRef.current) {
        dragRafRef.current = window.requestAnimationFrame(() => {
          dragRafRef.current = 0;
          const currentDrag = dragRef.current;
          if (!currentDrag) return;
          applyLiveWidth(liveWidthRef.current, currentDrag.snappedWidth !== null);
        });
      }
    },
    [direction, minWidth, finishResize, storageKey, cancelDragRaf, releaseDragShield, applyLiveWidth, setHandleSnapped, motionToken],
  );

  // While the width follows a drag or a glide, what is laid out at the open
  // width follows the card (`data-rail-sizing`, styles/base/layout.css) and
  // --rail-open-w holds: it is inherited, so each step that wrote it
  // restyled the whole rail (4,000 to 5,800 elements a step, traced).
  const sizing = resizing || gliding;
  const [restWidth, setRestWidth] = useState(shownWidth);
  if (!sizing && restWidth !== shownWidth) setRestWidth(shownWidth);
  useLayoutEffect(() => {
    setRailSizing(motionToken, sizing && open);
    if (!sizing) liveWidthRef.current = shownWidth;
  }, [sizing, open, shownWidth, motionToken]);

  const pace = windowWidth !== null && windowWidth <= FLOATING_WINDOW_WIDTH ? FLOATING_PACE : DOCKED_PACE;
  const move = `${pace.duration}ms ${pace.easing}`;
  const style = {
    width: `${open ? shownWidth : COLLAPSED_RAIL_WIDTH}px`,
    minWidth: `${open ? minWidth : COLLAPSED_RAIL_WIDTH}px`,
    transition: resizing || gliding ? "none" : `width ${move}, min-width ${move}`,
    // The open width: what only the open rail shows is laid out at it in
    // both states (styles/base/layout.css). It changes only while the
    // handle is dragged, never on opening or closing.
    "--rail-open-w": `${shownWidth}px`,
    // The rail's move as a duration and a curve, for what moves or fades
    // with the width inside it.
    "--rail-move-duration": `${pace.duration}ms`,
    "--rail-move-easing": pace.easing,
    "--rail-fade-duration": `${RAIL_FADE_MS}ms`,
  } as CSSProperties & Record<"--rail-open-w", string>;
  if (sizing) style["--rail-open-w"] = `${restWidth}px`;

  return {
    style,
    /** The open rail's width, in both states. */
    openWidth: shownWidth,
    /** The duration and curve of the move, for what is animated by script with it. */
    pace,
    /** Closed and at rest: true once a close has arrived, false from the
     *  render that opens. */
    closedSettled,
    /** Spread on the rail's shell next to `style`. */
    shellProps: {
      ref: shellRef,
      "data-rail-closed": closedSettled ? "" : undefined,
      "data-rail-sizing": sizing && open ? "" : undefined,
      onTransitionEnd: (event: { target: EventTarget; currentTarget: EventTarget; propertyName: string }) => {
        if (event.target !== event.currentTarget || event.propertyName !== "width") return;
        stopTransitioning();
        if (!open) settleClose();
      },
    },
    /** The handle is mounted in both states, at one place among the card's
     *  children: mounting it on open and removing it on close changed
     *  whether the rail's content was the card's first child, which
     *  restyled every element that a `:first-child` rule anywhere could
     *  match (2,000 in the left sidebar, about 20 ms of the click's frame,
     *  traced). Closed, or closing, it takes no pointer and is hidden from
     *  assistive technology (styles/base/layout.css). */
    resizeHandleProps: {
      ref: handleRef,
      className: "rail-resize-handle",
      "data-edge": direction === 1 ? "right" : "left",
      "data-off": open ? undefined : "",
      "aria-hidden": open ? undefined : true,
      "data-resizing": resizing,
      "data-snapped": resizing && snappedState ? "" : undefined,
      onPointerDown,
      onPointerMove,
      onPointerUp: finishResize,
      onPointerCancel: finishResize,
      onLostPointerCapture: finishResize,
      ...(storageKey ? {
        role: "separator",
        "aria-orientation": "vertical" as const,
        "aria-label": translateText("Resize panel", "调整面板宽度"),
        "aria-valuemin": minWidth,
        "aria-valuemax": limit,
        "aria-valuenow": shownWidth,
        ...(open ? {
          tabIndex: 0,
          onKeyDown,
          onDoubleClick: resetWidth,
        } : {}),
      } : {}),
    },
  };
}
