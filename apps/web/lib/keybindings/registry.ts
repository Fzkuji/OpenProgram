/**
 * Every keyboard shortcut of the Web UI goes through here.
 *
 * A feature registers a handler for an action id of the shared table
 * (`registerShortcut("chat.find", handler)`); one keydown listener on the
 * window finds the actions the press fires (with the keys in force: the
 * defaults plus the person's keybindings.json), and calls their handlers in
 * table order. A handler that returns `false` passes ("not now"); the first
 * one that takes the press stops it. A key handler that must run inside its
 * own element (the message input, a web page's pane) asks `eventFires(id,
 * event)` instead, so it sees the same keys and chords.
 *
 * In the desktop App the menu actions (`menu: true`) are the App menu's
 * accelerators, so the window listener leaves them to the menu
 * (`setMenuOwnedByShell`).
 *
 * The bindings come in through `setBindings`; store.ts loads them from the
 * Worker and writes the person's changes back.
 */
import {
  ACTIONS,
  actionFires,
  chordStart,
  defaultBindings,
  livePending,
  newChordState,
  resolveBindings,
  type KeySequence,
  type Overrides,
  type Platform,
  type ResolvedBindings,
  type Surface,
} from "./core.ts";
import { isModifierOnly, platformOf, strokeMatches, type KeyEventLike } from "./keyboard-event.ts";

export type ShortcutHandler = (event: KeyboardEvent) => boolean | void;

interface State {
  overrides: Overrides;
  resolved: ResolvedBindings;
  /** The file the overrides live in, for the Settings page. */
  path: string;
  loaded: boolean;
}

function detectSurfaces(): Surface[] {
  const desktop = typeof window !== "undefined" && !!(window as { openprogramDesktop?: unknown }).openprogramDesktop;
  return desktop ? ["web", "desktop"] : ["web"];
}

let platform: Platform = platformOf();
let surfaces: Surface[] = detectSurfaces();
let state: State = {
  overrides: {},
  resolved: defaultBindings({ surfaces, platform }),
  path: "",
  loaded: false,
};
const listeners = new Set<() => void>();
const handlers = new Map<string, Set<ShortcutHandler>>();
const chord = newChordState();
let suspended = 0;
let menuOwnedByShell = false;

export function getKeybindings(): State {
  return state;
}

export function subscribeKeybindings(listener: () => void): () => void {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

/** Take the person's overrides (the file's object) and resolve them. */
export function setBindings(overrides: Overrides, path = state.path): void {
  state = {
    overrides,
    resolved: resolveBindings(overrides, { surfaces, platform }),
    path,
    loaded: true,
  };
  for (const listener of [...listeners]) listener();
}

/** For tests and the desktop App: which platform and surfaces to resolve for. */
export function configureKeybindings(options: { platform?: Platform; surfaces?: Surface[] }): void {
  if (options.platform) platform = options.platform;
  if (options.surfaces) surfaces = options.surfaces;
  const { loaded } = state;
  setBindings(state.overrides, state.path);
  state = { ...state, loaded };
}

export function keybindingSurfaces(): Surface[] {
  return surfaces;
}

export function keybindingPlatform(): Platform {
  return platform;
}

/** The desktop App's menu carries the menu actions' keys. */
export function setMenuOwnedByShell(owned: boolean): void {
  menuOwnedByShell = owned;
}

/** While a shortcut is being recorded nothing fires. Returns the resume. */
export function suspendShortcuts(): () => void {
  suspended += 1;
  chord.pending = null;
  let done = false;
  return () => {
    if (done) return;
    done = true;
    suspended -= 1;
  };
}

export function shortcutsSuspended(): boolean {
  return suspended > 0;
}

export function bindingsOf(id: string): KeySequence[] {
  return state.resolved.byAction[id] ?? [];
}

/** Whether `event` fires `id` with the keys now in force (and any chord
 *  begun by the press before). */
export function eventFires(id: string, event: KeyEventLike & { isComposing?: boolean }): boolean {
  if (suspended || event.isComposing) return false;
  const pending = livePending(chord, Date.now());
  return actionFires(state.resolved, id, (stroke) => strokeMatches(stroke, event), pending);
}

/** For a held action (push to talk): whether letting go of this key ends it. */
export function releasesHold(id: string, event: Pick<KeyboardEvent, "key" | "code">): boolean {
  return bindingsOf(id).some((sequence) => {
    const stroke = sequence.at(-1)!;
    const probe = { key: event.key, code: event.code, ctrlKey: stroke.ctrl, altKey: stroke.alt, shiftKey: stroke.shift, metaKey: stroke.cmd };
    if (strokeMatches(stroke, probe)) return true;
    return (stroke.alt && event.key === "Alt") || (stroke.ctrl && event.key === "Control")
      || (stroke.shift && event.key === "Shift") || (stroke.cmd && event.key === "Meta");
  });
}

export interface ShortcutOptions {
  /** Run before the focused element sees the press, so an editor that
   *  binds the same key cannot keep it (the command palette, split view). */
  capture?: boolean;
}

export function registerShortcut(id: string, handler: ShortcutHandler, options: ShortcutOptions = {}): () => void {
  const table = options.capture ? captureHandlers : handlers;
  let set = table.get(id);
  if (!set) table.set(id, (set = new Set()));
  set.add(handler);
  install();
  return () => {
    set.delete(handler);
    if (set.size === 0) table.delete(id);
  };
}

const captureHandlers = new Map<string, Set<ShortcutHandler>>();
const MENU_IDS = new Set(ACTIONS.filter((a) => a.menu).map((a) => a.id));

function fire(table: Map<string, Set<ShortcutHandler>>, event: KeyboardEvent, pending: ReturnType<typeof livePending>): boolean {
  const test = (stroke: Parameters<typeof strokeMatches>[0]) => strokeMatches(stroke, event);
  for (const action of ACTIONS) {
    const set = table.get(action.id);
    if (!set?.size) continue;
    if (menuOwnedByShell && MENU_IDS.has(action.id)) continue;
    if (!actionFires(state.resolved, action.id, test, pending)) continue;
    for (const handler of [...set]) {
      if (handler(event) === false) continue;
      event.preventDefault();
      return true;
    }
  }
  return false;
}

/** The window's capture listener: the handlers that go first. */
export function dispatchKeydownCapture(event: KeyboardEvent): boolean {
  if (suspended || event.isComposing || isModifierOnly(event) || event.defaultPrevented) return false;
  return fire(captureHandlers, event, livePending(chord, Date.now()));
}

/** The window's listener, after the focused element had the press.
 *  Exported for tests. */
export function dispatchKeydown(event: KeyboardEvent): boolean {
  if (suspended || event.isComposing || isModifierOnly(event)) return false;
  const now = Date.now();
  const pending = livePending(chord, now);
  chord.pending = null;
  // An element's own handler took the press (the input sent, a menu moved).
  if (event.defaultPrevented) return false;
  if (fire(handlers, event, pending)) return true;
  const test = (stroke: Parameters<typeof strokeMatches>[0]) => strokeMatches(stroke, event);
  if (!pending) {
    const start = chordStart(state.resolved, test);
    if (start) {
      chord.pending = start;
      chord.at = now;
      event.preventDefault();
      return true;
    }
  }
  return false;
}

let installed = false;
function install(): void {
  if (installed || typeof window === "undefined") return;
  installed = true;
  window.addEventListener("keydown", dispatchKeydownCapture, true);
  // On the document: after the focused element, before the window's own
  // listeners (Esc leaving full screen waits for the graph's selection).
  document.addEventListener("keydown", dispatchKeydown);
}
