"use client";

/**
 * Shared reduced-motion observer backed by a single `MediaQueryList` per
 * browsing context. Avoids allocating hundreds of redundant `matchMedia`
 * queries and React effect listeners across mounted icons, action buttons,
 * and motion primitives while staying reactive to OS preference changes
 * (and resilient to test environments that swap `window.matchMedia`).
 */
import { useSyncExternalStore } from "react";

const QUERY = "(prefers-reduced-motion: reduce)";

let cachedMatchMedia: typeof window.matchMedia | null = null;
let cachedList: MediaQueryList | null = null;
let attached = false;
const listeners = new Set<() => void>();

function notify(): void {
  for (const listener of listeners) listener();
}

function detach(): void {
  if (cachedList && attached) {
    cachedList.removeEventListener?.("change", notify);
    attached = false;
  }
}

function queryList(): MediaQueryList | null {
  if (typeof window === "undefined" || typeof window.matchMedia !== "function") {
    detach();
    cachedMatchMedia = null;
    cachedList = null;
    return null;
  }
  if (cachedMatchMedia !== window.matchMedia) {
    detach();
    cachedMatchMedia = window.matchMedia;
    cachedList = window.matchMedia(QUERY);
    if (listeners.size > 0 && cachedList) {
      cachedList.addEventListener?.("change", notify);
      attached = true;
    }
  }
  return cachedList;
}

/** Synchronous check for `(prefers-reduced-motion: reduce)`. */
export function prefersReducedMotion(): boolean {
  return queryList()?.matches ?? false;
}

/** Subscribe to OS reduced-motion preference changes via the shared query. */
export function subscribeReducedMotion(onChange: () => void): () => void {
  const list = queryList();
  listeners.add(onChange);
  if (list && !attached) {
    list.addEventListener?.("change", notify);
    attached = true;
  }
  return () => {
    listeners.delete(onChange);
    if (listeners.size === 0) detach();
  };
}

/** Reactive reduced-motion hook using one shared MediaQueryList app-wide. */
export function usePrefersReducedMotion(): boolean {
  return useSyncExternalStore(subscribeReducedMotion, prefersReducedMotion, () => false);
}
