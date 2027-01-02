/**
 * The one module that writes localStorage (lint rule
 * perf/no-local-storage-write). A write blocks the main thread for the whole
 * payload, so an unchanged value is not written again, and a full quota or a
 * blocked store (private mode, sandboxed frame) is reported, never thrown.
 */

function store(): Storage | null {
  try {
    return typeof localStorage === "undefined" ? null : localStorage;
  } catch {
    return null;
  }
}

/** Store `value` under `key`; false when the store is missing or full. */
export function writeLocal(key: string, value: string): boolean {
  const target = store();
  if (!target) return false;
  try {
    if (target.getItem(key) === value) return true;
    target.setItem(key, value);
    return true;
  } catch {
    return false;
  }
}

/** Remove `key`; false when the store is missing, throws, or leaves the key behind. */
export function removeLocal(key: string): boolean {
  const target = store();
  if (!target) return false;
  try {
    if (target.getItem(key) !== null) target.removeItem(key);
    return target.getItem(key) === null;
  } catch {
    return false;
  }
}

export function readLocal(key: string): string | null {
  const target = store();
  if (!target) return null;
  try {
    return target.getItem(key);
  } catch {
    return null;
  }
}

/** A Storage-shaped adapter (zustand `createJSONStorage`, persisted caches)
 *  whose writes go through this module. */
export const localStorageAdapter = {
  getItem: readLocal,
  setItem: (key: string, value: string): void => { writeLocal(key, value); },
  removeItem: (key: string): void => { removeLocal(key); },
};
