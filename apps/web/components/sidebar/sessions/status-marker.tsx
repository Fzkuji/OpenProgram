"use client";
/** The leading status marker on a conversation row: working, needs input,
 *  failed, unread or idle, drawn as one glyph slot. */

import { AnimatePresence, motion, useReducedMotion } from "framer-motion";
import { Spinner } from "@/components/ui/spinner";
import styles from "../sidebar.module.css";

type MarkerState = "working" | "needs_input" | "failed" | "unread" | "idle";

/** The dot to the left of a conversation title, mirroring Claude Code's
 *  status markers (colours sampled from claude.ai/code):
 *   - working      → a green spinning arc (a task is running)
 *   - needs_input  → a filled amber dot (#ffd014 — awaiting the user)
 *   - failed       → a filled red dot (#f2615a — failed, not yet seen)
 *   - unread       → a filled blue dot (#5aa6f2 — finished, not yet seen)
 *   - idle         → a filled gray dot (done & seen), at every width
 *  Fixed 16px slot so titles stay aligned regardless of state. A change
 *  of state cross-fades the two marks (scale + opacity) instead of
 *  swapping them in one frame. */
export function StatusMarker({
  state,
  labels,
}: {
  state: MarkerState;
  labels: { working: string; needsInput: string; failed: string; unread: string };
}) {
  const reducedMotion = useReducedMotion();
  return (
    <span className={`${styles.convMarker} relative flex h-4 w-[16px] shrink-0`} data-marker={state} data-flip-point="">
      <AnimatePresence initial={false}>
        <motion.span
          key={state}
          className="absolute inset-0 flex items-center justify-center"
          initial={{ opacity: 0, scale: 0.4 }}
          animate={{ opacity: 1, scale: 1 }}
          exit={{ opacity: 0, scale: 0.4 }}
          transition={{ duration: reducedMotion ? 0 : 0.2, ease: [0.2, 0.7, 0.2, 1] }}
        >
          <MarkerGlyph state={state} labels={labels} />
        </motion.span>
      </AnimatePresence>
    </span>
  );
}

function MarkerGlyph({
  state,
  labels,
}: {
  state: MarkerState;
  labels: { working: string; needsInput: string; failed: string; unread: string };
}) {
  if (state === "working") {
    return (
      <Spinner
        variant="ring"
        data-flip-glyph="ring"
        className="block text-[color:var(--status-working)]"
        role="img"
        aria-label={labels.working}
        data-tip={labels.working}
      />
    );
  }
  if (state === "needs_input") {
    // Awaiting the user → amber filled dot.
    return (
      <span
        data-flip-glyph="dot"
        className="block size-[8px] shrink-0 rounded-full bg-[color:var(--status-needs-input)]"
        aria-label={labels.needsInput}
        data-tip={labels.needsInput}
      />
    );
  }
  if (state === "failed") {
    // Failed, not yet opened → red filled dot.
    return (
      <span
        data-flip-glyph="dot"
        className="block size-[8px] shrink-0 rounded-full bg-[color:var(--status-failed)]"
        aria-label={labels.failed}
        data-tip={labels.failed}
      />
    );
  }
  if (state === "unread") {
    // Finished, not yet opened → blue filled dot.
    return (
      <span
        data-flip-glyph="dot"
        className="block size-[8px] shrink-0 rounded-full bg-[color:var(--status-unread)]"
        aria-label={labels.unread}
        data-tip={labels.unread}
      />
    );
  }
  // Done and seen: a plain gray dot. A project's guide line stops over and
  // under it (.convMarker).
  return (
    <span
      data-flip-glyph="dot"
      className="block size-[8px] shrink-0 rounded-full"
      style={{
        background: "color-mix(in srgb, var(--text-secondary) 55%, var(--bg-sidebar, var(--bg-secondary)))",
      }}
      aria-hidden="true"
    />
  );
}
