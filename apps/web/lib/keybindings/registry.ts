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
  defaultBindings,
  livePending,
  newChordState,
  resolveBindings,
  sameStroke,
  type KeySequence,
  type KeyStroke,
  type Overrides,
  type Platform,
  type ResolvedBindings,
  type Surface,
} from "./core.ts";
import {
  isModifierOnly,
  normalizeKeyEvent,
  platformOf,
  strokeMatchesNormalized,
  strokeModifierMask,
  type KeyEventLike,
  type NormalizedKeyEvent,
} from "./keyboard-event.ts";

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

type ChordEntry = { order: number; id: string; first: KeyStroke };
interface StrokeIndex {
  single: Map<string, number[]>;
  chordSecond: Map<string, ChordEntry[]>;
  chordFirst: Map<string, KeyStroke>;
  hasChords: boolean;
}

const bk = (mask: number, key: string) => `${mask}:${key}`;

function buildStrokeIndex(resolved: ResolvedBindings): StrokeIndex {
  const single = new Map<string, number[]>();
  const chordSecond = new Map<string, ChordEntry[]>();
  const chordFirst = new Map<string, KeyStroke>();
  let hasChords = false;
  const indexChord = (order: number, id: string, first: KeyStroke, second: KeyStroke) => {
    hasChords = true;
    const k0 = bk(strokeModifierMask(first), first.key);
    if (!chordFirst.has(k0)) chordFirst.set(k0, first);
    const k1 = bk(strokeModifierMask(second), second.key);
    const list = chordSecond.get(k1);
    const entry = { order, id, first };
    if (list) list.push(entry);
    else chordSecond.set(k1, [entry]);
  };
  const seen = new Set<string>();
  for (let order = 0; order < ACTIONS.length; order++) {
    const id = ACTIONS[order]!.id;
    seen.add(id);
    for (const seq of resolved.byAction[id] ?? []) {
      if (seq.length === 1) {
        const k = bk(strokeModifierMask(seq[0]!), seq[0]!.key);
        const list = single.get(k);
        if (!list) single.set(k, [order]);
        else if (list[list.length - 1] !== order) list.push(order);
      } else if (seq.length === 2) {
        indexChord(order, id, seq[0]!, seq[1]!);
      }
    }
  }
  for (const [id, seqs] of Object.entries(resolved.byAction)) {
    if (seen.has(id)) continue;
    for (const seq of seqs) if (seq.length === 2) indexChord(1e9, id, seq[0]!, seq[1]!);
  }
  return { single, chordSecond, chordFirst, hasChords };
}

function getBucket<T>(map: Map<string, T>, norm: NormalizedKeyEvent, slot: 0 | 1 | 2): T | undefined {
  if (slot === 0) return norm.place ? map.get(bk(norm.mask, norm.place)) : undefined;
  if (slot === 1) return norm.typed && norm.typed !== norm.place ? map.get(bk(norm.mask, norm.typed)) : undefined;
  return norm.shiftedPunct ? map.get(bk(norm.mask & 11, norm.typed)) : undefined;
}

let platform: Platform = platformOf();
let surfaces: Surface[] = detectSurfaces();
let state: State = {
  overrides: {},
  resolved: defaultBindings({ surfaces, platform }),
  path: "",
  loaded: false,
};
let strokeIndex: StrokeIndex = buildStrokeIndex(state.resolved);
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
  const resolved = resolveBindings(overrides, { surfaces, platform });
  state = {
    overrides,
    resolved,
    path,
    loaded: true,
  };
  strokeIndex = buildStrokeIndex(resolved);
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
  const norm = normalizeKeyEvent(event);
  return actionFires(state.resolved, id, (stroke) => strokeMatchesNormalized(stroke, norm), pending);
}

/** For a held action (push to talk): whether letting go of this key ends it. */
export function releasesHold(id: string, event: Pick<KeyboardEvent, "key" | "code">): boolean {
  return bindingsOf(id).some((sequence) => {
    const stroke = sequence.at(-1)!;
    const probe = { key: event.key, code: event.code, ctrlKey: stroke.ctrl, altKey: stroke.alt, shiftKey: stroke.shift, metaKey: stroke.cmd };
    if (strokeMatchesNormalized(stroke, normalizeKeyEvent(probe))) return true;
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

function invokeAction(
  table: Map<string, Set<ShortcutHandler>>,
  actionId: string,
  event: KeyboardEvent,
): boolean {
  const set = table.get(actionId);
  if (!set?.size) return false;
  if (menuOwnedByShell && MENU_IDS.has(actionId)) return false;
  for (const handler of [...set]) {
    if (handler(event) === false) continue;
    event.preventDefault();
    return true;
  }
  return false;
}

function fire(
  table: Map<string, Set<ShortcutHandler>>,
  event: KeyboardEvent,
  norm: NormalizedKeyEvent,
  pending: ReturnType<typeof livePending>,
): boolean {
  if (!table.size) return false;
  if (pending && strokeIndex.hasChords) {
    const done: ChordEntry[] = [];
    for (const slot of [0, 1, 2] as const) {
      for (const e of getBucket(strokeIndex.chordSecond, norm, slot) ?? []) {
        if (sameStroke(e.first, pending)) done.push(e);
      }
    }
    if (done.length) {
      done.sort((a, b) => a.order - b.order);
      for (let i = 0; i < done.length; i++) {
        if (i && done[i]!.order === done[i - 1]!.order) continue;
        if (invokeAction(table, done[i]!.id, event)) return true;
      }
      return false;
    }
  }
  const b0 = getBucket(strokeIndex.single, norm, 0);
  const b1 = getBucket(strokeIndex.single, norm, 1);
  const b2 = getBucket(strokeIndex.single, norm, 2);
  if (!b0 && !b1 && !b2) return false;
  const orders = (b0 ? 1 : 0) + (b1 ? 1 : 0) + (b2 ? 1 : 0) === 1
    ? (b0 ?? b1 ?? b2)!
    : [...(b0 ?? []), ...(b1 ?? []), ...(b2 ?? [])].sort((a, b) => a - b);
  for (let i = 0; i < orders.length; i++) {
    if (i && orders[i] === orders[i - 1]) continue;
    if (invokeAction(table, ACTIONS[orders[i]!]!.id, event)) return true;
  }
  return false;
}

function indexedChordStart(norm: NormalizedKeyEvent): KeyStroke | null {
  return strokeIndex.hasChords
    ? getBucket(strokeIndex.chordFirst, norm, 0)
      ?? getBucket(strokeIndex.chordFirst, norm, 1)
      ?? getBucket(strokeIndex.chordFirst, norm, 2)
      ?? null
    : null;
}

/** The window's capture listener: the handlers that go first. */
export function dispatchKeydownCapture(event: KeyboardEvent): boolean {
  if (suspended || event.isComposing || isModifierOnly(event) || event.defaultPrevented) return false;
  if (captureHandlers.size === 0) return false;
  const norm = normalizeKeyEvent(event);
  return fire(captureHandlers, event, norm, chord.pending ? livePending(chord, Date.now()) : null);
}

/** The window's listener, after the focused element had the press.
 *  Exported for tests. */
export function dispatchKeydown(event: KeyboardEvent): boolean {
  if (suspended || event.isComposing || isModifierOnly(event)) return false;
  const now = chord.pending || strokeIndex.hasChords ? Date.now() : 0;
  const pending = chord.pending ? livePending(chord, now) : null;
  chord.pending = null;
  // An element's own handler took the press (the input sent, a menu moved).
  if (event.defaultPrevented) return false;
  const norm = normalizeKeyEvent(event);
  if (fire(handlers, event, norm, pending)) return true;
  if (!pending && strokeIndex.hasChords) {
    const start = indexedChordStart(norm);
    if (start) {
      chord.pending = start;
      chord.at = now || Date.now();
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
