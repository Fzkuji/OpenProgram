"use client";
/** The leading status marker on a conversation row: working, needs input,
 *  failed, unread or idle, drawn as one glyph slot. */

import { useLayoutEffect, useRef, useState } from "react";
import { Spinner } from "@/components/ui/spinner";
import { useTranslation } from "@/lib/i18n";
import { stateWords, type ConversationState } from "@/lib/session-store/conversation-state";
import styles from "../sidebar.module.css";
import { STATE_COLOR } from "./state-dot";

const CROSSFADE_MS = 200;
const CROSSFADE_EASE = "cubic-bezier(0.2, 0.7, 0.2, 1)";

/** Shared module-level reduced-motion query: zero per-row matchMedia listeners. */
let reducedQuery: MediaQueryList | null = null;
function prefersReducedMotion(): boolean {
  if (typeof window === "undefined" || typeof window.matchMedia !== "function") return false;
  if (!reducedQuery) reducedQuery = window.matchMedia("(prefers-reduced-motion: reduce)");
  return reducedQuery?.matches === true;
}

/** The dot to the left of a conversation title, mirroring Claude Code's
 *  status markers (colours sampled from claude.ai/code):
 *   - working      → a green spinning arc (a task is running)
 *   - needs_input  → a filled amber dot (#ffd014 — awaiting the user)
 *   - failed       → a filled red dot (#f2615a — failed, not yet seen)
 *   - unread       → a filled blue dot (#5aa6f2 — finished, not yet seen)
 *   - idle         → a filled gray dot (done & seen), at every width
 *  Fixed 16px slot so titles stay aligned regardless of state. A change
 *  of state cross-fades the two marks (scale + opacity) on demand via WAAPI
 *  instead of mounting Framer Motion AnimatePresence per row. */
export function StatusMarker({ state }: { state: ConversationState }) {
  const [prevState, setPrevState] = useState<ConversationState>(state);
  const [transition, setTransition] = useState<{ from: ConversationState; to: ConversationState; gen: number } | null>(null);
  const enterRef = useRef<HTMLSpanElement>(null);
  const exitRef = useRef<HTMLSpanElement>(null);

  // Detect post-mount state transitions without triggering on initial render.
  if (prevState !== state) {
    setPrevState(state);
    if (!prefersReducedMotion()) {
      setTransition((cur) => ({ from: prevState, to: state, gen: (cur?.gen ?? 0) + 1 }));
    } else if (transition !== null) {
      setTransition(null);
    }
  }

  useLayoutEffect(() => {
    if (!transition) return;
    const enterEl = enterRef.current;
    const exitEl = exitRef.current;
    const opts: KeyframeAnimationOptions = { duration: CROSSFADE_MS, easing: CROSSFADE_EASE, fill: "both" };
    const enterAnim = enterEl?.animate?.(
      [{ opacity: 0, transform: "scale(0.4)" }, { opacity: 1, transform: "scale(1)" }],
      opts,
    );
    const exitAnim = exitEl?.animate?.(
      [{ opacity: 1, transform: "scale(1)" }, { opacity: 0, transform: "scale(0.4)" }],
      opts,
    );
    const timer = window.setTimeout(() => {
      setTransition((cur) => (cur?.gen === transition.gen ? null : cur));
    }, CROSSFADE_MS);
    return () => {
      window.clearTimeout(timer);
      enterAnim?.cancel?.();
      exitAnim?.cancel?.();
    };
  }, [transition]);

  return (
    <span className={`${styles.convMarker} relative flex h-4 w-[16px] shrink-0`} data-marker={state} data-flip-point="">
      {transition ? (
        <span
          ref={exitRef}
          key={`exit:${transition.gen}:${transition.from}`}
          className="pointer-events-none absolute inset-0 flex items-center justify-center"
        >
          <MarkerGlyph state={transition.from} />
        </span>
      ) : null}
      <span
        ref={enterRef}
        key={transition ? `enter:${transition.gen}:${state}` : state}
        className="absolute inset-0 flex items-center justify-center"
      >
        <MarkerGlyph state={state} />
      </span>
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
