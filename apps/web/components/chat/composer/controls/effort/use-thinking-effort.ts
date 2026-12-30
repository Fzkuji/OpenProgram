"use client";

/** Thinking-effort selector state. */

import { useCallback, useMemo, useState } from "react";

import { harnessOf } from "@/lib/models/harnesses";
import { useSessionStore } from "@/lib/session-store";

import {
  useBoundComposerSettings,
  useBoundSetComposerSettings,
} from "../../state/use-composer-settings";
import { useSessionAgentSettings } from "../../state/use-session-agent-settings";

const DEFAULT_THINKING: ThinkingEffort = "medium";
/** Drawn until some model's levels are known, so the pill is in the first
 *  paint. */
const FALLBACK_OPTIONS: ThinkingOption[] = ["low", "medium", "high", "xhigh", "max"].map((value) => ({ value }));

export type ThinkingEffort = string;

export interface ThinkingOption {
  value: string;
  desc?: string;
  /** The level this model falls back to when the user has not picked one
   *  (the backend's `default`, an agent invocation's `defaultThinking`, or
   *  `medium` for the pre-hydration fallback list). The effort card hangs
   *  its "Recommended" caption under this option. */
  recommended?: boolean;
}

function markRecommended(
  options: ThinkingOption[],
  value: string | undefined,
): ThinkingOption[] {
  if (!value || !options.some((o) => o.value === value)) return options;
  return options.map((o) => (o.value === value ? { ...o, recommended: true } : o));
}

export interface ThinkingEffortHook {
  thinking: ThinkingEffort;
  options: ThinkingOption[];
  menuOpen: boolean;
  setMenuOpen: (v: boolean | ((prev: boolean) => boolean)) => void;
  /** Update the selection without closing the popover (slider drag). */
  set: (level: ThinkingEffort) => void;
}

export function useThinkingEffort(): ThinkingEffortHook {
  // `stored` is the user's raw last pick — now per-session (store's
  // scope's settings.thinking, persisted + isolated per chat). "" means
  // "no explicit pick" → fall through to DEFAULT/backend default below.
  // It is NOT sent as-is — the exposed `thinking` is always re-derived
  // against the CURRENT model's options (clamp).
  // Bound to this composer subtree's session scope.
  const settings = useBoundComposerSettings();
  const storedRaw = settings.thinking;
  const invocation = settings.agentInvocation;
  const setComposerSettings = useBoundSetComposerSettings();
  // This conversation's model levels; the focused one's answer until they
  // arrive.
  const chat = useSessionAgentSettings().chat;
  const own = chat?.thinking;
  const focused = useSessionStore((state) => (own ? null : state.thinkingConfig));
  const config = own ?? focused;
  // An outside agent's model that lists no levels takes none: no list to pick from.
  const outside = !!(chat?.harness ?? harnessOf(chat?.provider));
  const noLevels = outside && Array.isArray(own?.options) && own.options.length === 0
    && !(own as { pending?: boolean } | undefined)?.pending;
  // Its levels are not read yet: no control until they are, rather than levels it may not take.
  const waiting = outside && !!(own as { pending?: boolean } | undefined)?.pending;
  const [menuOpen, setMenuOpen] = useState(false);
  // `recommended` marks the model's default so the card can label it; the
  // server always sends `default` alongside a non-empty option list, so
  // only the pre-hydration fallback list leans on DEFAULT_THINKING.
  // One list per config: the same levels keep their array, so the controls
  // drawn from it are not redrawn by every composer render.
  const levels = config?.options?.length ? config.options : FALLBACK_OPTIONS;
  const backendDefault = config?.default;
  const stored: ThinkingEffort = storedRaw || (outside && backendDefault ? backendDefault : DEFAULT_THINKING);
  const options = useMemo(
    () => invocation
      ? markRecommended(
          (invocation.thinkingLevels ?? []).map((value) => ({ value })),
          invocation.defaultThinking,
        )
      : noLevels || waiting ? []
      : markRecommended(levels, backendDefault ?? DEFAULT_THINKING),
    [invocation, noLevels, waiting, levels, backendDefault],
  );

  // CLAMP: the value actually exposed (and sent with chat turns) must
  // be one the current model supports. If the stored pick isn't in
  // the current option list — e.g. `minimal` persisted, then the
  // agent switched to gpt-5.5 which only does none/low/medium/high/
  // xhigh — fall back to the backend default (or the first option).
  // Without this clamp the stale pick reached the API and 400'd:
  // "'minimal' is not supported with the 'gpt-5.5' model".
  const thinking = invocation
    ? storedRaw || invocation.defaultThinking || ""
    : noLevels ? ""
    // Not read yet: the person's own pick goes as chosen, and the engine takes the model's nearest level.
    : waiting ? storedRaw || ""
    : options.some((o) => o.value === stored) ? stored : backendDefault ?? options[0]?.value ?? stored;

  const set = useCallback((level: ThinkingEffort) => {
    setComposerSettings({ thinking: level, ...(invocation ? { agentInvocation: { ...invocation, thinkingEffort: level } } : {}) });
  }, [setComposerSettings, invocation]);

  return { thinking, options, menuOpen, setMenuOpen, set };
}
