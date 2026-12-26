"use client";
/** The leading status marker on a conversation row: working, needs input,
 *  failed, unread or idle, drawn as one glyph slot. */

import { AnimatePresence, motion, useReducedMotion } from "framer-motion";
import { Spinner } from "@/components/ui/spinner";
import { useTranslation } from "@/lib/i18n";
import { stateWords, type ConversationState } from "@/lib/session-store/conversation-state";
import styles from "../sidebar.module.css";
import { STATE_COLOR } from "./state-dot";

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
export function StatusMarker({ state }: { state: ConversationState }) {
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
          <MarkerGlyph state={state} />
        </motion.span>
      </AnimatePresence>
    </span>
  );
}

function MarkerGlyph({ state }: { state: ConversationState }) {
  const { text } = useTranslation();
  const label = stateWords(state, text);
  if (state === "working") {
    return (
      <Spinner
        variant="ring"
        data-flip-glyph="ring"
        className="block text-[color:var(--status-working)]"
        role="img"
        aria-label={label}
        data-tip={label}
      />
    );
  }
  if (state !== "idle") {
    return (
      <span
        data-flip-glyph="dot"
        className="block size-[8px] shrink-0 rounded-full"
        style={{ background: STATE_COLOR[state] }}
        aria-label={label}
        data-tip={label}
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
