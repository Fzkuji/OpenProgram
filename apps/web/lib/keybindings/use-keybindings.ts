"use client";

/**
 * React's side of the shortcut registry: the keys in force, a handler for an
 * action while a component is mounted, and the key caps a hint shows.
 */
import { useEffect, useLayoutEffect, useRef, useSyncExternalStore } from "react";

import { defaultBindings, formatSequence, strokeCaps, type Platform, type ResolvedBindings } from "./core.ts";
import { getKeybindings, registerShortcut, subscribeKeybindings, type ShortcutHandler } from "./registry.ts";

// The prerendered page says macOS; a Windows or Linux browser corrects it
// right after, without a hydration mismatch (as lib/shortcut-keys.ts).
const SERVER = { overrides: {}, resolved: defaultBindings({ surfaces: ["web"], platform: "mac" }), path: "", loaded: false };

export function useKeybindings(): ReturnType<typeof getKeybindings> {
  return useSyncExternalStore(subscribeKeybindings, getKeybindings, () => SERVER);
}

/** Run `handler` when `id` fires, while mounted and `enabled`. Return
 *  `false` from it to pass the press on. */
export function useShortcut(id: string, handler: ShortcutHandler, enabled = true): void {
  const ref = useRef(handler);
  useLayoutEffect(() => { ref.current = handler; });
  useEffect(() => {
    if (!enabled) return;
    return registerShortcut(id, (event) => ref.current(event));
  }, [id, enabled]);
}

/** The caps of an action's first key for `data-tip-keys` ("⌘ ⇧ T",
 *  "Ctrl Shift T"); undefined when it has none. */
export function capsOf(resolved: ResolvedBindings, id: string, platform: Platform = resolved.platform): string | undefined {
  const sequence = resolved.byAction[id]?.[0];
  if (!sequence) return undefined;
  return sequence.map((stroke) => strokeCaps(stroke, platform).join(" ")).join("  ");
}

export function useShortcutCaps(id: string): string | undefined {
  const { resolved } = useKeybindings();
  return capsOf(resolved, id);
}

/** An action's first key as the platform writes it ("⌘⇧T", "Ctrl+Shift+T");
 *  undefined when it has none or `id` is undefined. */
export function useShortcutLabel(id: string | undefined): string | undefined {
  const { resolved } = useKeybindings();
  const sequence = id ? resolved.byAction[id]?.[0] : undefined;
  return sequence ? formatSequence(sequence, resolved.platform) : undefined;
}
