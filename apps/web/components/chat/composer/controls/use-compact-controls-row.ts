"use client";

import { useLayoutEffect, type RefObject } from "react";

import { subscribeInterfaceView } from "@/lib/interface-view/store";
import { onViewportMotionSettle, viewportMoving } from "@/lib/tabs/canvas/rail-motion";

const COMPACT_HYSTERESIS = 12;

/** Read the row's border-box inline size directly from a ResizeObserverEntry
 *  so resize callbacks never force a synchronous layout via `row.clientWidth`
 *  when an earlier observer in the same turn mutated DOM elsewhere. */
function observedInlineSize(entries: readonly ResizeObserverEntry[]): number | undefined {
  const entry = entries[entries.length - 1];
  if (!entry) return undefined;
  const borderInline = entry.borderBoxSize?.[0]?.inlineSize;
  if (typeof borderInline === "number") return Math.round(borderInline);
  const contentWidth = entry.contentRect?.width;
  return typeof contentWidth === "number" && contentWidth > 0 ? Math.round(contentWidth) : undefined;
}

/** Progressive collapse tiers for the composer bottom controls row:
 *  0  full — all labels visible
 *  1  AgentConfigBadge ("Default") icon-only
 *  2  + ThinkingEffort icon-only
 *  3  + HarnessBadge icon-only
 *  4  + PermissionBadge icon-only
 *  5  + AgentBadge (model name) icon-only (`data-compact="true"`) */
export const MAX_COMPACT_TIER = 5;

/** Pick the least-collapsed tier whose measured width fits `available`,
 *  requiring `hysteresis` px of slack before expanding back to a roomier tier. */
export function pickCompactTier(
  available: number,
  tierNeeds: readonly number[],
  currentTier: number,
  hysteresis = COMPACT_HYSTERESIS,
): number {
  for (let candidate = 0; candidate < tierNeeds.length; candidate += 1) {
    const slack = candidate < currentTier ? hysteresis : 0;
    if (tierNeeds[candidate] <= available + 1 - slack) return candidate;
  }
  return tierNeeds.length;
}

/** A content change is measured once the row has been still this long.
 *  Labels change with an animation (an effort level slides its words,
 *  a model name fades in) and the copy costs a forced layout of the row,
 *  about 10 ms (traced): measured in the next frame it landed in the
 *  middle of that animation. Waiting past it moves the cost to a frame
 *  where nothing moves, and a burst of changes (the outgoing label
 *  leaving later) is measured once. */
const SETTLE_MS = 320;

/** Floating parts of the row (the expanded effort card): out of flow, so
 *  nothing inside them changes the row's need. A level change animates
 *  the card's labels and slider; measuring the row for each of those
 *  cost a forced layout in the frame, about 8 ms (traced). */
const FLOATING = ".effort-card";

function insideFloating(node: Node): boolean {
  const element = node instanceof Element ? node : node.parentElement;
  return !!element?.closest(FLOATING);
}

/** Width the row's clusters take at full size: the sum of the in-flow
 *  children plus the gaps between them. */
function clustersWidth(row: HTMLElement): number {
  const gap = parseFloat(getComputedStyle(row).columnGap || "0") || 0;
  let total = 0;
  let count = 0;
  for (const child of Array.from(row.children)) {
    // Hover tips and floating cards (the expanded effort card) are out of
    // flow; only laid-out clusters take room.
    const position = getComputedStyle(child).position;
    if (position === "fixed" || position === "absolute") continue;
    const width = child.getBoundingClientRect().width;
    if (!width) continue;
    total += width;
    count += 1;
  }
  return total + gap * Math.max(0, count - 1);
}

/**
 * Collapse the bottom control row's labels (permission, chat model,
 * exec model, effort) to their role icons when the controls do not fit.
 *
 * The row's need depends on which tool toggles are on and how long the
 * model names are, so no fixed container width is right. The full-size
 * need is measured on a hidden copy of the row, never on the row itself:
 * the row's Buttons transition every property, so a live row that just
 * left compact mode still reports its compact widths mid-transition and
 * would be judged to fit. The copy sits beside the row at max-content
 * width with `data-measuring` (no shrinking, no transitions), is read
 * synchronously and removed before paint. Expanding again needs
 * COMPACT_HYSTERESIS px of slack so the row doesn't flap at the boundary.
 * The result is `data-compact="true"` on the row.
 *
 * The full-size need depends only on the row's content, so it is measured
 * when the content or classes change (a tool toggled, a model or effort
 * switched; SETTLE_MS after the last change) and when web fonts finish
 * loading. A resize only compares that
 * need with the new width: cloning and laying out the row on every frame
 * of a pane or window resize made dragging stutter.
 *
 * A resize is judged in the ResizeObserver callback, where layout is
 * already done and reading the row's width costs nothing; an animation
 * frame read it before the frame's own layout and forced one, every frame
 * a pane moved. The flag is written only when the answer changes.
 */
export function useCompactControlsRow(ref: RefObject<HTMLDivElement | null>) {
  useLayoutEffect(() => {
    const row = ref.current;
    if (!row) return;

    let frame = 0;
    let settle = 0;
    let tier = 0;
    let fullNeed = 0;
    let tierNeeds: number[] | null = null;
    let stale = true;
    let dirtyWhileMoving = false;

    const writeTier = (target: HTMLElement, next: number) => {
      const tierAttr = next > 0 ? String(next) : undefined;
      if (target.dataset.compactTier !== tierAttr) {
        if (tierAttr) target.dataset.compactTier = tierAttr;
        else delete target.dataset.compactTier;
      }
      const compactAttr = next >= MAX_COMPACT_TIER ? "true" : undefined;
      if (target.dataset.compact !== compactAttr) {
        if (compactAttr) target.dataset.compact = compactAttr;
        else delete target.dataset.compact;
      }
    };

    const measureTiers = (): number[] => {
      const host = row.parentElement;
      if (!host) return [];
      const probe = row.cloneNode(true) as HTMLElement;
      delete probe.dataset.compact;
      delete probe.dataset.compactTier;
      probe.dataset.measuring = "true";
      probe.setAttribute("aria-hidden", "true");
      probe.setAttribute("inert", "");
      for (const node of Array.from(probe.querySelectorAll("[id]"))) node.removeAttribute("id");
      // The expanded effort card floats out of flow and takes no room;
      // copying it (its canvas, slider and labels) only made the copy dear.
      for (const node of Array.from(probe.querySelectorAll(FLOATING))) node.remove();
      probe.style.cssText =
        "position:absolute;left:0;top:0;width:max-content;max-width:none;" +
        "visibility:hidden;pointer-events:none;contain:layout style;";
      host.appendChild(probe);
      try {
        const out: number[] = [];
        for (let candidate = 0; candidate < MAX_COMPACT_TIER; candidate += 1) {
          writeTier(probe, candidate);
          out.push(Math.ceil(clustersWidth(probe)));
        }
        return out;
      } finally {
        probe.remove();
      }
    };

    // A full-size row with room to spare needs no copy: flex items shrink
    // only when there is no free space, so its clusters already sit at
    // their natural widths. Measured once the row is still, it is read
    // as laid out. The copy is paid only when the row actually overflows
    // or is already collapsed.
    const liveWidth = (available: number) => {
      if (row.dataset.compact === "true" || row.dataset.compactTier) return 0;
      const width = clustersWidth(row);
      return width < available - 1 ? width : 0;
    };

    const apply = (observedWidth?: number) => {
      const available = observedWidth ?? row.clientWidth;
      if (available <= 0) return;
      if (stale) {
        if (viewportMoving()) {
          dirtyWhileMoving = true;
          return;
        }
        const live = Math.ceil(liveWidth(available));
        if (live > 0) {
          fullNeed = live;
          tierNeeds = null;
          stale = false;
        } else {
          const measured = measureTiers();
          if (measured.length > 0 && measured[0] > 0) {
            tierNeeds = measured;
            fullNeed = measured[0];
            stale = false;
          } else {
            return;
          }
        }
      }
      if (fullNeed <= 0) return;
      let next: number;
      if (tier === 0 && !tierNeeds && fullNeed <= available + 1) {
        next = 0;
      } else {
        if (!tierNeeds) {
          // Never clone the row DOM and run 5 synchronous forced layouts mid-
          // viewport motion; defer measurement until motion settles post-paint.
          if (viewportMoving()) {
            dirtyWhileMoving = true;
            return;
          }
          const measured = measureTiers();
          if (measured.length === 0 || measured[0] <= 0) return;
          tierNeeds = measured;
          fullNeed = measured[0];
        }
        next = pickCompactTier(available, tierNeeds, tier);
      }
      dirtyWhileMoving = false;
      if (
        next === tier
        && (next >= MAX_COMPACT_TIER) === (row.dataset.compact === "true")
        && (next > 0 ? String(next) : undefined) === row.dataset.compactTier
      ) {
        return;
      }
      tier = next;
      writeTier(row, tier);
    };

    // Content changes measure the copy once the row has settled, once for
    // a burst of them; a resize alone compares in the observer. A need not
    // yet measured (the row had no width) is measured in a frame.
    const later = () => {
      if (viewportMoving()) {
        dirtyWhileMoving = true;
        return;
      }
      if (!frame) frame = requestAnimationFrame(() => { frame = 0; apply(); });
    };
    const measure = () => {
      stale = true;
      tierNeeds = null;
      later();
    };
    const measureSettled = () => {
      window.clearTimeout(settle);
      settle = window.setTimeout(() => { settle = 0; measure(); }, SETTLE_MS);
    };
    const resized = (entries: ResizeObserverEntry[]) => {
      if (stale) later();
      else apply(observedInlineSize(entries));
    };

    const resizeObserver =
      typeof ResizeObserver === "undefined" ? null : new ResizeObserver(resized);
    resizeObserver?.observe(row, { box: "border-box" });

    // Toggling a tool, switching model or effort changes the labels or a
    // chip's classes. The compact flip itself only touches the row's own
    // attributes.
    const mutationObserver =
      typeof MutationObserver === "undefined"
        ? null
        : new MutationObserver((records) => {
            if (records.every((record) => record.target === row || insideFloating(record.target))) return;
            measureSettled();
          });
    mutationObserver?.observe(row, {
      childList: true,
      characterData: true,
      subtree: true,
      attributes: true,
      attributeFilter: ["class"],
    });

    // Labels measured before a web font loads are too narrow.
    const fonts = typeof document !== "undefined" ? document.fonts : undefined;
    fonts?.addEventListener?.("loadingdone", measure);
    void fonts?.ready?.then(measure);

    measure();
    // The simple view leaves chips out by style alone.
    const stopFollowingView = subscribeInterfaceView(measure);
    const offMotion = onViewportMotionSettle(() => {
      if (!dirtyWhileMoving) return;
      dirtyWhileMoving = false;
      if (frame) { cancelAnimationFrame(frame); frame = 0; }
      apply();
    });
    return () => {
      offMotion();
      stopFollowingView();
      cancelAnimationFrame(frame);
      window.clearTimeout(settle);
      resizeObserver?.disconnect();
      mutationObserver?.disconnect();
      fonts?.removeEventListener?.("loadingdone", measure);
      delete row.dataset.compact;
      delete row.dataset.compactTier;
    };
  }, [ref]);
}
