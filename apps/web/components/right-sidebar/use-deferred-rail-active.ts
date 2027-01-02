"use client";

import { useEffect, useState } from "react";
import { afterNextPaint } from "../../lib/nav/after-paint.ts";
import { onViewportMotionSettle, railsMoving } from "../../lib/tabs/canvas/rail-motion.ts";

/** Coordinates right-sidebar panel activation with rail motion:
 *  - `live`: false while hidden; when flipping `false -> true` during a rail
 *    open/close transition (`railsMoving()`), waits for `onViewportMotionSettle`
 *    (or `afterNextPaint` on tab switches) so Frame 0 of the click never runs
 *    heavy synchronous scans or network bursts. Mounts already active when
 *    initialized with `active === true && !railsMoving()`.
 *  - `keepRendered`: stays true across the 150ms–200ms rail close fade-out so
 *    the closing view fades cleanly instead of flashing blank (`#104`), then
 *    releases once the close settles so inactive views drop live subscriptions. */
export function useRailPanelActivity(active: boolean): { live: boolean; keepRendered: boolean } {
  const [ready, setReady] = useState(() => active && !railsMoving());
  const [closingFade, setClosingFade] = useState(false);

  if (!active && ready) {
    setReady(false);
    setClosingFade(true);
  } else if (active && closingFade) {
    setClosingFade(false);
  }

  useEffect(() => {
    if (!active || ready) return;
    let offSettle: (() => void) | null = null;
    const activate = () => {
      if (railsMoving()) {
        offSettle?.();
        offSettle = onViewportMotionSettle(() => {
          if (!railsMoving()) setReady(true);
        });
        return;
      }
      setReady(true);
    };
    if (railsMoving()) {
      offSettle = onViewportMotionSettle(activate);
      return () => { offSettle?.(); };
    }
    const cancelPaint = afterNextPaint(activate);
    return () => {
      cancelPaint();
      offSettle?.();
    };
  }, [active, ready]);

  useEffect(() => {
    if (active || !closingFade) return;
    let offSettle: (() => void) | null = null;
    const clear = () => {
      if (railsMoving()) {
        offSettle?.();
        offSettle = onViewportMotionSettle(() => {
          if (!railsMoving()) setClosingFade(false);
        });
        return;
      }
      setClosingFade(false);
    };
    if (railsMoving()) {
      offSettle = onViewportMotionSettle(clear);
      return () => { offSettle?.(); };
    }
    let cancelled = false;
    queueMicrotask(() => {
      if (!cancelled) clear();
    });
    return () => {
      cancelled = true;
      offSettle?.();
    };
  }, [active, closingFade]);

  const live = active && ready;
  return { live, keepRendered: live || closingFade };
}
