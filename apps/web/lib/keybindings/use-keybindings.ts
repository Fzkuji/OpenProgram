"use client";

/**
 * React's side of the shortcut registry: the keys in force, a handler for an
 * action while a component is mounted, and the key caps a hint shows.
 */
import { useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore } from "react";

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

const getPlatform = () => getKeybindings().resolved.platform;
const getServerPlatform = () => SERVER.resolved.platform;

export function useShortcutCaps(id: string): string | undefined {
  return useSyncExternalStore(
    subscribeKeybindings,
    () => capsOf(getKeybindings().resolved, id),
    () => capsOf(SERVER.resolved, id),
  );
}

/** An action's first key as the platform writes it ("⌘⇧T", "Ctrl+Shift+T");
 *  undefined when it has none or `id` is undefined. */
export function useShortcutLabel(id: string | undefined): string | undefined {
  return useSyncExternalStore(
    subscribeKeybindings,
    () => {
      const { resolved } = getKeybindings();
      const sequence = id ? resolved.byAction[id]?.[0] : undefined;
      return sequence ? formatSequence(sequence, resolved.platform) : undefined;
    },
    () => {
      const sequence = id ? SERVER.resolved.byAction[id]?.[0] : undefined;
      return sequence ? formatSequence(sequence, SERVER.resolved.platform) : undefined;
    },
  );
}

/** True while the platform's primary modifier (Command on macOS, Control
 *  elsewhere) has been held down cleanly for `delayMs` without pressing
 *  another key — used to reveal subtle shortcut hints across the sidebar. */
export function useModKeyHeld(delayMs = 180): boolean {
  const platform = useSyncExternalStore(subscribeKeybindings, getPlatform, getServerPlatform);
  const target = platform === "mac" ? "Meta" : "Control";
  const [held, setHeld] = useState(false);

  useEffect(() => {
    let timer: ReturnType<typeof setTimeout> | null = null;
    const clear = () => {
      if (timer !== null) {
        clearTimeout(timer);
        timer = null;
      }
      setHeld(false);
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === target) {
        if (event.repeat || event.altKey || event.shiftKey) {
          clear();
          return;
        }
        if (timer !== null) return;
        timer = setTimeout(() => {
          timer = null;
          setHeld(true);
        }, delayMs);
        return;
      }
      clear();
    };
    const onKeyUp = (event: KeyboardEvent) => {
      if (event.key === target) clear();
    };
    const onVisibility = () => {
      if (document.hidden) clear();
    };
    window.addEventListener("keydown", onKeyDown, true);
    window.addEventListener("keyup", onKeyUp, true);
    window.addEventListener("blur", clear);
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      if (timer !== null) clearTimeout(timer);
      window.removeEventListener("keydown", onKeyDown, true);
      window.removeEventListener("keyup", onKeyUp, true);
      window.removeEventListener("blur", clear);
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [target, delayMs]);

  return held;
}
