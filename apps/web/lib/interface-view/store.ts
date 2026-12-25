/**
 * What a window shows: the simple or the full view (`interface.view`), and
 * whether personal information is covered (`interface.hide_personal`). Both
 * are settings of the install, so the terminal, the phone and every other
 * window follow a change made in one of them.
 *
 * This store is the window's copy. Its last value is kept in localStorage,
 * which gives the first frame of the next start (theme-bootstrap.ts puts it on
 * <html>) and tells the App's small windows, which have no connection of their
 * own. The shell reads the setting itself (use-interface-sync.ts).
 *
 * A change applies here at once and is then saved. When it cannot be saved it
 * still holds in this window, whatever a later read says, until the next
 * change: somebody who covers their name before sharing the screen must not
 * have it uncovered by a read of the old value.
 */
import { useSyncExternalStore } from "react";
import { writeLocal } from "../storage/local-storage.ts";
import { HIDE_ATTRIBUTE, INTERFACE_KEY, SIMPLE_ATTRIBUTE } from "./keys.ts";

export interface InterfaceView {
  simple: boolean;
  hidePersonal: boolean;
}

export const VIEW_SETTING = "interface.view";
export const HIDE_SETTING = "interface.hide_personal";

const DEFAULTS: InterfaceView = { simple: false, hidePersonal: false };
const listeners = new Set<() => void>();
let current: InterfaceView | null = null;
/** Values changed here that the Worker has not confirmed. */
let own: Partial<InterfaceView> = {};

function stored(): InterfaceView {
  try {
    const saved = JSON.parse(localStorage.getItem(INTERFACE_KEY) || "null") as Partial<InterfaceView> | null;
    return { simple: saved?.simple === true, hidePersonal: saved?.hidePersonal === true };
  } catch {
    return DEFAULTS;
  }
}

/** Put the values on <html>, for style sheets. */
function mark(view: InterfaceView): void {
  const root = typeof document === "undefined" ? null : document.documentElement;
  root?.toggleAttribute(SIMPLE_ATTRIBUTE, view.simple);
  root?.toggleAttribute(HIDE_ATTRIBUTE, view.hidePersonal);
}

function put(next: InterfaceView, keep = true): void {
  const before = interfaceView();
  if (before.simple === next.simple && before.hidePersonal === next.hidePersonal) return;
  current = next;
  mark(next);
  if (keep) writeLocal(INTERFACE_KEY, JSON.stringify(next)); // Not stored, it still holds for this window.
  for (const listener of [...listeners]) listener();
}

export function interfaceView(): InterfaceView {
  if (typeof window === "undefined") return DEFAULTS;
  current ??= stored();
  return current;
}

/** What the Worker says the settings are. */
export function acceptSaved(saved: InterfaceView): void {
  put({ ...saved, ...own });
}

/** Change it in this window, before it is saved. */
export function changeHere(change: Partial<InterfaceView>): void {
  own = { ...own, ...change };
  put({ ...interfaceView(), ...change });
}

/** The Worker holds `change` now; its later values count again. */
export function confirmSaved(change: Partial<InterfaceView>): void {
  const left = { ...own };
  for (const key of Object.keys(change) as (keyof InterfaceView)[]) {
    if (left[key] === change[key]) delete left[key];
  }
  own = left;
}

export function subscribeInterfaceView(listener: () => void): () => void {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

/** Follow the other windows of this browser. Returns the stop. */
export function followOtherWindows(): () => void {
  mark(interfaceView());
  const onStorage = (event: StorageEvent) => {
    // Storage that was cleared says nothing about the view: what is covered stays so until the next read.
    if (event.key === INTERFACE_KEY && event.newValue !== null) put({ ...stored(), ...own }, false);
  };
  window.addEventListener("storage", onStorage);
  return () => window.removeEventListener("storage", onStorage);
}

export function useSimpleView(): boolean {
  return useSyncExternalStore(subscribeInterfaceView, () => interfaceView().simple, () => false);
}

export function useHidePersonal(): boolean {
  return useSyncExternalStore(subscribeInterfaceView, () => interfaceView().hidePersonal, () => false);
}

/** For tests: a window that has just opened. */
export function forgetInterfaceView(): void {
  current = null;
  own = {};
}
