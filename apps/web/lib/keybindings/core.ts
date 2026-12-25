/**
 * Keyboard shortcuts: the one table and the rules every surface shares.
 *
 * The Web UI, the desktop App and the terminal UI (apps/cli imports this
 * file) read the same action table (openprogram/state/user/keybinding_actions.json)
 * and the same file of the person's changes, `<state dir>/keybindings.json`:
 *
 *   { "app.commandPalette": "mod+p", "chat.find": ["mod+f", "ctrl+s"],
 *     "input.queue": "none", "tabs.reopen": "mod+k mod+t" }
 *
 * A value is one key, a list of keys, or "none" to switch the action off; a
 * key is modifiers and a key joined by "+", and two keys separated by a space
 * are a chord (press the first, then the second). `mod` is ⌘ on macOS and
 * Ctrl elsewhere (always Ctrl in a terminal), so one file works everywhere.
 *
 * Rules, the same on every surface:
 * - A key the person binds leaves every default action that shares it in an
 *   overlapping context: their choice wins.
 * - Two of their own bindings on one key (or a key and a chord starting with
 *   it) are a conflict; both keep it and both show the conflict.
 * - An id in the file that this surface does not have is left alone: it is
 *   another surface's.
 *
 * Pure: no imports but the table, so Node tests and the terminal UI load it
 * as it is. Design: docs/reference/design/ui/keybindings.html.
 */
import type { Text } from "../i18n/format";
import table from "../../../../openprogram/state/user/keybinding_actions.json" with { type: "json" };

export type Surface = "web" | "desktop" | "tui";
export type Platform = "mac" | "windows" | "linux";
/** Where an action is live. `global` reaches every other context except a
 *  terminal's queued-message list; the message input and the conversation
 *  around it see each other's keys. */
export type KeyContext = "global" | "input" | "chat" | "queue" | "graph" | "webpage";

export interface ActionDef {
  id: string;
  group: string;
  context: KeyContext;
  surfaces: Surface[];
  keys: string[];
  keysMac?: string[];
  keysWindows?: string[];
  title: { en: string; zh: string };
  /** Shown but cannot be changed. */
  reserved?: boolean;
  /** A desktop menu accelerator: one key, no chord. */
  menu?: boolean;
  /** Registered with the operating system: works while another app is in front. */
  system?: boolean;
  /** Held down, released to finish (push to talk). */
  hold?: boolean;
}

export interface GroupDef { id: string; title: { en: string; zh: string } }

export const GROUPS: readonly GroupDef[] = table.groups as GroupDef[];
export const ACTIONS: readonly ActionDef[] = table.actions as ActionDef[];
const BY_ID = new Map(ACTIONS.map((action) => [action.id, action]));

export function actionDef(id: string): ActionDef | undefined {
  return BY_ID.get(id);
}

/** The surfaces a running app serves: a browser tab is `web`, the desktop
 *  App is `web` plus `desktop`, the terminal UI is `tui`. */
export function actionsFor(surfaces: readonly Surface[]): ActionDef[] {
  return ACTIONS.filter((action) => action.surfaces.some((s) => surfaces.includes(s)));
}

export function defaultKeys(action: ActionDef, platform: Platform): string[] {
  if (platform === "mac" && action.keysMac) return action.keysMac;
  if (platform === "windows" && action.keysWindows) return action.keysWindows;
  return action.keys;
}

// --------------------------------------------------------------- key syntax

/** One key press: a key name and the modifiers held. */
export interface KeyStroke {
  key: string;
  ctrl: boolean;
  alt: boolean;
  shift: boolean;
  /** ⌘ on macOS, the Windows key elsewhere (`super` in a terminal). */
  cmd: boolean;
}

/** One key, or a chord of two. */
export type KeySequence = KeyStroke[];

/** What `mod` stands for: ⌘ in a macOS window, Ctrl in every other window
 *  and in every terminal. */
export type Primary = "cmd" | "ctrl";

export function primaryFor(surface: Surface, platform: Platform): Primary {
  return surface !== "tui" && platform === "mac" ? "cmd" : "ctrl";
}

const NAMED = new Set([
  "escape", "enter", "tab", "space", "backspace", "delete", "insert",
  "up", "down", "left", "right", "home", "end", "pageup", "pagedown",
  ...Array.from({ length: 24 }, (_, i) => `f${i + 1}`),
]);
const KEY_ALIASES: Record<string, string> = {
  esc: "escape", return: "enter", del: "delete", ins: "insert", pgup: "pageup", pgdn: "pagedown",
  arrowup: "up", arrowdown: "down", arrowleft: "left", arrowright: "right", plus: "+", minus: "-",
};
const MOD_ALIASES: Record<string, keyof Omit<KeyStroke, "key"> | "mod"> = {
  mod: "mod", ctrl: "ctrl", control: "ctrl", alt: "alt", option: "alt", opt: "alt", meta: "alt",
  shift: "shift", cmd: "cmd", command: "cmd", super: "cmd", win: "cmd",
};

/** `"mod+shift+t"` → a stroke; null when it cannot be read. */
export function parseStroke(raw: string, primary: Primary): KeyStroke | null {
  const text = raw.trim().toLowerCase();
  if (!text) return null;
  // The key itself may be "+": "mod++", "+".
  let parts: string[];
  if (text === "+") parts = ["+"];
  else if (text.endsWith("++")) parts = [...text.slice(0, -2).split("+"), "+"];
  else parts = text.split("+");
  const stroke: KeyStroke = { key: "", ctrl: false, alt: false, shift: false, cmd: false };
  for (let i = 0; i < parts.length; i++) {
    const part = parts[i]!;
    if (i < parts.length - 1) {
      const mod = MOD_ALIASES[part];
      if (!mod) return null;
      if (mod === "mod") stroke[primary] = true;
      else stroke[mod] = true;
      continue;
    }
    const key = KEY_ALIASES[part] ?? part;
    if (NAMED.has(key) || [...key].length === 1) stroke.key = key;
    else return null;
  }
  return stroke.key ? stroke : null;
}

/** `"mod+k mod+s"` → two strokes; null when it cannot be read. */
export function parseSequence(raw: string, primary: Primary): KeySequence | null {
  const steps = raw.trim().split(/\s+/).filter(Boolean);
  if (!steps.length || steps.length > 2) return null;
  const strokes = steps.map((step) => parseStroke(step, primary));
  return strokes.every(Boolean) ? (strokes as KeyStroke[]) : null;
}

/** The file's spelling, with `mod` for the primary modifier so the line
 *  works on the other platforms too. */
export function serializeStroke(stroke: KeyStroke, primary: Primary): string {
  const mods: string[] = [];
  if (stroke[primary]) mods.push("mod");
  if (stroke.ctrl && primary !== "ctrl") mods.push("ctrl");
  if (stroke.alt) mods.push("alt");
  if (stroke.shift) mods.push("shift");
  if (stroke.cmd && primary !== "cmd") mods.push("cmd");
  return [...mods, stroke.key].join("+");
}

export function serializeSequence(sequence: KeySequence, primary: Primary): string {
  return sequence.map((stroke) => serializeStroke(stroke, primary)).join(" ");
}

export function sameStroke(a: KeyStroke, b: KeyStroke): boolean {
  return a.key === b.key && a.ctrl === b.ctrl && a.alt === b.alt && a.shift === b.shift && a.cmd === b.cmd;
}

export function sameSequence(a: KeySequence, b: KeySequence): boolean {
  return a.length === b.length && a.every((stroke, i) => sameStroke(stroke, b[i]!));
}

/** Two sequences cannot both work: equal, or one is the other's first step. */
export function sequencesClash(a: KeySequence, b: KeySequence): boolean {
  const n = Math.min(a.length, b.length);
  for (let i = 0; i < n; i++) if (!sameStroke(a[i]!, b[i]!)) return false;
  return true;
}

/** A held action, and a desktop menu accelerator (the same key in a
 *  browser tab), take one key. */
export function takesChord(action: ActionDef): boolean {
  return !action.hold && !action.menu;
}

export function hasModifier(stroke: KeyStroke): boolean {
  return stroke.ctrl || stroke.alt || stroke.cmd;
}

// ------------------------------------------------------------------ display

const MAC_MODIFIERS = { ctrl: "⌃", alt: "⌥", shift: "⇧", cmd: "⌘" } as const;
const MAC_GLYPHS: Record<string, string> = {
  escape: "Esc", enter: "↩", tab: "⇥", space: "Space", backspace: "⌫", delete: "⌦",
  up: "↑", down: "↓", left: "←", right: "→", home: "↖", end: "↘", pageup: "⇞", pagedown: "⇟",
};
const TEXT_NAMES: Record<string, string> = {
  escape: "Esc", enter: "Enter", tab: "Tab", space: "Space", backspace: "Backspace", delete: "Delete",
  insert: "Insert", up: "↑", down: "↓", left: "←", right: "→", home: "Home", end: "End",
  pageup: "PageUp", pagedown: "PageDown",
};

function keyCap(key: string, mac: boolean): string {
  const named = mac ? MAC_GLYPHS[key] ?? TEXT_NAMES[key] : TEXT_NAMES[key];
  if (named) return named;
  if (/^f\d+$/.test(key)) return key.toUpperCase();
  return key.length === 1 ? key.toUpperCase() : key;
}

/** The caps of one stroke, in the order a platform writes them:
 *  ["⌃", "⌥", "⇧", "⌘", "K"] on macOS, ["Ctrl", "Alt", "Shift", "K"] elsewhere. */
export function strokeCaps(stroke: KeyStroke, platform: Platform): string[] {
  const mac = platform === "mac";
  const caps: string[] = [];
  if (mac) {
    for (const mod of ["ctrl", "alt", "shift", "cmd"] as const) if (stroke[mod]) caps.push(MAC_MODIFIERS[mod]);
  } else {
    if (stroke.ctrl) caps.push("Ctrl");
    if (stroke.alt) caps.push("Alt");
    if (stroke.shift) caps.push("Shift");
    if (stroke.cmd) caps.push(platform === "windows" ? "Win" : "Super");
  }
  caps.push(keyCap(stroke.key, mac));
  return caps;
}

/** "⌘⇧T" on macOS, "Ctrl+Shift+T" elsewhere; a chord's steps are separated
 *  by a space. */
export function formatSequence(sequence: KeySequence, platform: Platform): string {
  return sequence
    .map((stroke) => strokeCaps(stroke, platform).join(platform === "mac" ? "" : "+"))
    .join(" ");
}

/** The terminal's spelling: "ctrl+shift+p", "↑", "esc". */
export function formatTerminal(sequence: KeySequence): string {
  const glyph: Record<string, string> = { up: "↑", down: "↓", left: "←", right: "→", escape: "esc" };
  return sequence.map((stroke) => {
    const mods = [stroke.ctrl && "ctrl", stroke.alt && "alt", stroke.shift && "shift", stroke.cmd && "cmd"].filter(Boolean);
    return [...mods, glyph[stroke.key] ?? stroke.key].join("+");
  }).join(" ");
}

// --------------------------------------------------------------- resolution

export function contextsOverlap(a: KeyContext, b: KeyContext): boolean {
  if (a === b) return true;
  if (a === "queue" || b === "queue") return false;
  if (a === "global" || b === "global") return true;
  return (a === "input" && b === "chat") || (a === "chat" && b === "input");
}

/** The person's changes as the file holds them. */
export type Overrides = Record<string, string | string[]>;

export interface Conflict {
  /** The clashing key as the file spells it. */
  keys: string;
  actions: [string, string];
}

export interface ResolvedBindings {
  surfaces: Surface[];
  platform: Platform;
  primary: Primary;
  /** Every action of these surfaces with the keys now in force. */
  byAction: Record<string, KeySequence[]>;
  /** Actions the file changes. */
  overridden: Set<string>;
  /** Pairs of the person's own bindings on one key. */
  conflicts: Conflict[];
  /** Lines the file could not apply. */
  warnings: string[];
}

export interface ResolveOptions {
  surfaces: Surface[];
  platform: Platform;
  primary?: Primary;
  /** Strokes a surface keeps for itself (the terminal's Ctrl+C). */
  reservedStrokes?: KeyStroke[];
  /** Words the warnings in the reader's language. */
  text?: Text;
}

function parseList(values: string[], primary: Primary): KeySequence[] {
  return values.map((value) => parseSequence(value, primary)).filter((s): s is KeySequence => !!s);
}

export function defaultBindings(options: ResolveOptions): ResolvedBindings {
  const primary = options.primary ?? primaryFor(options.surfaces[0] ?? "web", options.platform);
  const byAction: Record<string, KeySequence[]> = {};
  for (const action of actionsFor(options.surfaces)) {
    byAction[action.id] = parseList(defaultKeys(action, options.platform), primary);
  }
  return {
    surfaces: [...options.surfaces], platform: options.platform, primary,
    byAction, overridden: new Set(), conflicts: [], warnings: [],
  };
}

/** Defaults plus the file's changes, with the rules above. */
export function resolveBindings(overrides: unknown, options: ResolveOptions): ResolvedBindings {
  const resolved = defaultBindings(options);
  const { primary } = resolved;
  const say: Text = options.text ?? ((en) => en);
  if (overrides === undefined || overrides === null) return resolved;
  if (typeof overrides !== "object" || Array.isArray(overrides)) {
    resolved.warnings.push(say("keybindings: the file must hold one object of action → key", "键盘快捷键：文件必须包含一个“操作 → 按键”的对象"));
    return resolved;
  }
  const own = new Map<string, ActionDef>(actionsFor(options.surfaces).map((a) => [a.id, a]));
  const user: Array<{ action: ActionDef; sequence: KeySequence }> = [];
  for (const [id, value] of Object.entries(overrides as Record<string, unknown>)) {
    if (id.startsWith("$")) continue; // "$schema" and comments
    const action = own.get(id);
    if (!action) {
      if (!BY_ID.has(id)) resolved.warnings.push(say(`keybindings: unknown action "${id}"`, `键盘快捷键：没有操作“${id}”`));
      continue;
    }
    if (action.reserved) {
      resolved.warnings.push(say(`keybindings: "${id}" cannot be changed`, `键盘快捷键：“${id}”不能更改`));
      continue;
    }
    const raw = typeof value === "string" ? [value] : Array.isArray(value) ? value : null;
    if (!raw || raw.some((v) => typeof v !== "string")) {
      resolved.warnings.push(say(`keybindings: "${id}" needs a key, a list of keys, or "none"`, `键盘快捷键：“${id}”需要一个按键、一组按键或 "none"`));
      continue;
    }
    const sequences: KeySequence[] = [];
    let problem = "";
    for (const text of raw as string[]) {
      if (text.trim().toLowerCase() === "none") continue;
      const sequence = parseSequence(text, primary);
      if (!sequence) { problem = say(`cannot read key "${text}"`, `无法识别按键“${text}”`); break; }
      if (sequence.length > 1 && !takesChord(action)) {
        problem = say(`"${text}" is a chord; this action takes one key`, `“${text}”是组合序列，此操作只接受一个按键`);
        break;
      }
      if (sequence.length > 1 && !hasModifier(sequence[0]!)) {
        problem = say(`"${text}": a chord starts with a key held with a modifier`, `“${text}”：组合序列的第一个按键必须带修饰键`);
        break;
      }
      const reserved = (options.reservedStrokes ?? []).find((r) => sequence.some((s) => sameStroke(s, r)));
      if (reserved) { problem = say(`${formatTerminal([reserved])} is reserved`, `${formatTerminal([reserved])} 已保留`); break; }
      sequences.push(sequence);
    }
    if (problem) {
      resolved.warnings.push(say(`keybindings: "${id}": ${problem}`, `键盘快捷键：“${id}”：${problem}`));
      continue;
    }
    resolved.byAction[id] = sequences;
    resolved.overridden.add(id);
    for (const sequence of sequences) user.push({ action, sequence });
  }
  // A key the person bound leaves every default action in an overlapping
  // context; two of their own on one key are a conflict.
  const seen = new Set<string>();
  for (const { action, sequence } of user) {
    for (const other of own.values()) {
      if (other.id === action.id || !contextsOverlap(action.context, other.context)) continue;
      const keys = resolved.byAction[other.id] ?? [];
      if (!keys.some((k) => sequencesClash(k, sequence))) continue;
      if (resolved.overridden.has(other.id)) {
        const pair = [action.id, other.id].sort().join(" ");
        if (seen.has(pair)) continue;
        seen.add(pair);
        resolved.conflicts.push({ keys: serializeSequence(sequence, primary), actions: [action.id, other.id] });
        continue;
      }
      resolved.byAction[other.id] = keys.filter((k) => !sequencesClash(k, sequence));
    }
  }
  return resolved;
}

/** The other actions `sequence` would take a key from if `actionId` got it. */
export function clashesWith(resolved: ResolvedBindings, actionId: string, sequence: KeySequence): string[] {
  const action = BY_ID.get(actionId);
  if (!action) return [];
  return actionsFor(resolved.surfaces)
    .filter((other) => other.id !== actionId && contextsOverlap(action.context, other.context))
    .filter((other) => (resolved.byAction[other.id] ?? []).some((k) => sequencesClash(k, sequence)))
    .map((other) => other.id);
}

/** The conflicts one action is part of. */
export function conflictsOf(resolved: ResolvedBindings, actionId: string): Array<{ keys: string; other: string }> {
  return resolved.conflicts
    .filter((c) => c.actions.includes(actionId))
    .map((c) => ({ keys: c.keys, other: c.actions[0] === actionId ? c.actions[1] : c.actions[0] }));
}

/** The file entries to write so `actionId` has exactly `sequences`: the key
 *  moves to it, and any of the person's own bindings that held the key lose
 *  it (a default that held it gives it up on its own). `null` deletes an
 *  entry (back to the default). */
export function planAssign(
  resolved: ResolvedBindings,
  overrides: Overrides,
  actionId: string,
  sequences: KeySequence[],
): Record<string, string | string[] | null> {
  const { primary } = resolved;
  const changes: Record<string, string | string[] | null> = {};
  const action = BY_ID.get(actionId);
  if (!action) return changes;
  const write = (seqs: KeySequence[]) => {
    const values = seqs.map((s) => serializeSequence(s, primary));
    return values.length === 0 ? "none" : values.length === 1 ? values[0]! : values;
  };
  const defaults = parseList(defaultKeys(action, resolved.platform), primary);
  const isDefault = defaults.length === sequences.length && defaults.every((d, i) => sameSequence(d, sequences[i]!));
  changes[actionId] = isDefault && !anyStolen(resolved, actionId, defaults) ? null : write(sequences);
  for (const sequence of sequences) {
    for (const otherId of clashesWith(resolved, actionId, sequence)) {
      if (!(otherId in overrides) || !resolved.overridden.has(otherId)) continue;
      const kept = (resolved.byAction[otherId] ?? []).filter((k) => !sequencesClash(k, sequence));
      changes[otherId] = write(kept);
    }
  }
  return changes;
}

/** Whether another of the person's bindings holds one of these keys, so
 *  going back to the default would not give them back. */
function anyStolen(resolved: ResolvedBindings, actionId: string, sequences: KeySequence[]): boolean {
  return sequences.some((s) => clashesWith(resolved, actionId, s).some((id) => resolved.overridden.has(id)));
}

/** Apply `changes` (from `planAssign`, or `{ id: null }` to reset) to the file's object. */
export function applyChanges(overrides: Overrides, changes: Record<string, string | string[] | null>): Overrides {
  const next: Overrides = { ...overrides };
  for (const [id, value] of Object.entries(changes)) {
    if (value === null) delete next[id];
    else next[id] = value;
  }
  return next;
}

// ----------------------------------------------------------------- matching

/** Whether one stroke is what was pressed; each surface brings its own test. */
export type StrokeTest = (stroke: KeyStroke) => boolean;

/** The first key of a chord, waiting for the second. */
export interface ChordState {
  pending: KeyStroke | null;
  at: number;
}

export const CHORD_TIMEOUT_MS = 1500;

export function newChordState(): ChordState {
  return { pending: null, at: 0 };
}

export function livePending(state: ChordState, now: number): KeyStroke | null {
  return state.pending && now - state.at <= CHORD_TIMEOUT_MS ? state.pending : null;
}

/** Whether this press completes a chord of any action. */
function completesChord(resolved: ResolvedBindings, pending: KeyStroke, test: StrokeTest): boolean {
  return Object.values(resolved.byAction).some((seqs) =>
    seqs.some((s) => s.length === 2 && sameStroke(s[0]!, pending) && test(s[1]!)));
}

/** Whether `actionId` fires on this press. With a chord's first key
 *  pending, only chords that it completes fire. */
export function actionFires(
  resolved: ResolvedBindings,
  actionId: string,
  test: StrokeTest,
  pending: KeyStroke | null,
): boolean {
  const sequences = resolved.byAction[actionId] ?? [];
  if (pending && completesChord(resolved, pending, test)) {
    return sequences.some((s) => s.length === 2 && sameStroke(s[0]!, pending) && test(s[1]!));
  }
  return sequences.some((s) => s.length === 1 && test(s[0]!));
}

/** The stroke this press starts a chord with, or null. */
export function chordStart(resolved: ResolvedBindings, test: StrokeTest): KeyStroke | null {
  for (const seqs of Object.values(resolved.byAction)) {
    for (const s of seqs) if (s.length === 2 && test(s[0]!)) return s[0]!;
  }
  return null;
}

/** The settings change key the Worker gives a change of keybindings.json. */
export const KEYBINDINGS_CHANGE_KEY = "keybindings";

/** A `settings` notice concerns this file when it names it, or names nothing
 *  (a reconnect: whatever changed meanwhile was not told). */
export function concernsKeybindings(keys: readonly string[] | null): boolean {
  return keys === null || keys.includes(KEYBINDINGS_CHANGE_KEY);
}
