import { useCallback, useEffect, useState } from "react";

import type { DesktopUpdateState } from "./desktop-bridge";
import { useDesktopBridge } from "./use-desktop-bridge";

const stateCache = new WeakMap<object, DesktopUpdateState | null>();

/**
 * The desktop App's update state (main/self-update/update-service.js), kept
 * current by the state the main process pushes. Null in the browser, until
 * the first answer, or in a development App that disables self-updates.
 * The third element reports whether the desktop bridge has answered at least once.
 */
export function useDesktopUpdateState(): [DesktopUpdateState | null, (state: DesktopUpdateState) => void, boolean] {
  const bridge = useDesktopBridge();
  const updates = bridge?.updates ?? null;
  const [entry, setEntry] = useState<{
    updates: object | null;
    state: DesktopUpdateState | null;
    resolved: boolean;
  }>(() => ({
    updates,
    state: updates && stateCache.has(updates) ? (stateCache.get(updates) ?? null) : null,
    resolved: Boolean(updates && stateCache.has(updates)),
  }));
  const matches = entry.updates === updates;
  const state = matches
    ? entry.state
    : (updates && stateCache.has(updates) ? (stateCache.get(updates) ?? null) : null);
  const resolved = matches
    ? entry.resolved
    : Boolean(updates && stateCache.has(updates));

  useEffect(() => {
    if (!updates) return;
    let active = true;
    void updates.getState().then((next) => {
      const value = next ?? null;
      stateCache.set(updates, value);
      if (active) setEntry({ updates, state: value, resolved: true });
    }).catch((error: unknown) => {
      // The state pushed through onState fills in what this read missed.
      console.warn("The update state could not be read", error);
    });
    const unsubscribe = updates.onState((next) => {
      stateCache.set(updates, next);
      if (active) setEntry({ updates, state: next, resolved: true });
    });
    return () => {
      active = false;
      unsubscribe();
    };
  }, [updates]);
  const updateState = useCallback((next: DesktopUpdateState) => {
    if (updates) stateCache.set(updates, next);
    setEntry({ updates, state: next, resolved: true });
  }, [updates]);
  return [state, updateState, resolved];
}
