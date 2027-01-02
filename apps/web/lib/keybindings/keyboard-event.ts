/**
 * A browser key press in the terms of the shared table (core.ts): what was
 * pressed, and whether it is a given stroke.
 *
 * A key is matched by where it sits (`event.code`, named as on a US
 * keyboard) and by what it typed (`event.key`), so Option+U on macOS (a dead
 * key) is still U, Shift+1 is still 1 on every layout, and "?" matches the
 * key that types a question mark.
 */
import type { KeyStroke, Platform } from "./core.ts";
import { isMacPlatform, isWindowsPlatform } from "../shortcut-keys.ts";

export type KeyEventLike = Pick<KeyboardEvent, "key" | "code" | "ctrlKey" | "altKey" | "shiftKey" | "metaKey">;

const CODE_NAMES: Record<string, string> = {
  Minus: "-", Equal: "=", BracketLeft: "[", BracketRight: "]", Backslash: "\\", Semicolon: ";",
  Quote: "'", Backquote: "`", Comma: ",", Period: ".", Slash: "/", Space: "space", Enter: "enter",
  NumpadEnter: "enter", Escape: "escape", Tab: "tab", Backspace: "backspace", Delete: "delete",
  Insert: "insert", ArrowUp: "up", ArrowDown: "down", ArrowLeft: "left", ArrowRight: "right",
  Home: "home", End: "end", PageUp: "pageup", PageDown: "pagedown", IntlBackslash: "\\",
  NumpadAdd: "+", NumpadSubtract: "-", NumpadMultiply: "*", NumpadDivide: "/", NumpadDecimal: ".",
};
const KEY_NAMES: Record<string, string> = {
  " ": "space", Escape: "escape", Esc: "escape", Enter: "enter", Tab: "tab", Backspace: "backspace",
  Delete: "delete", Insert: "insert", ArrowUp: "up", ArrowDown: "down", ArrowLeft: "left",
  ArrowRight: "right", Home: "home", End: "end", PageUp: "pageup", PageDown: "pagedown",
};
const MODIFIER_KEYS = new Set(["Shift", "Control", "Alt", "Meta", "AltGraph", "CapsLock", "Fn", "OS", "Hyper", "Super"]);

/** The keyboard's platform, from lib/shortcut-keys.ts (the one place that reads it). */
export function platformOf(): Platform {
  if (isMacPlatform()) return "mac";
  return isWindowsPlatform() ? "windows" : "linux";
}

/** The key's place, as a US keyboard names it: "k", "1", "[", "up"; "" when unknown. */
export function codeName(code: string | undefined): string {
  if (!code) return "";
  if (/^Key[A-Z]$/.test(code)) return code.slice(3).toLowerCase();
  if (/^Digit\d$/.test(code)) return code.slice(5);
  if (/^Numpad\d$/.test(code)) return code.slice(6);
  if (/^F\d{1,2}$/.test(code)) return code.toLowerCase();
  return CODE_NAMES[code] ?? "";
}

/** What the key typed: "k", "?", "enter". */
export function keyName(key: string | undefined): string {
  if (!key) return "";
  if (KEY_NAMES[key]) return KEY_NAMES[key]!;
  if (/^F\d{1,2}$/.test(key)) return key.toLowerCase();
  return [...key].length === 1 ? key.toLowerCase() : "";
}

export function isModifierOnly(event: Pick<KeyboardEvent, "key">): boolean {
  return MODIFIER_KEYS.has(event.key);
}

export interface NormalizedKeyEvent {
  readonly mask: number;
  readonly place: string;
  readonly typed: string;
  readonly shiftedPunct: boolean;
}

export const strokeModifierMask = (s: Pick<KeyStroke, "ctrl" | "alt" | "shift" | "cmd">): number =>
  (s.ctrl ? 1 : 0) | (s.alt ? 2 : 0) | (s.shift ? 4 : 0) | (s.cmd ? 8 : 0);

/** Pre-normalize a keyboard event once per keydown so registry matching avoids
 *  repeating regex and Unicode code-point checks across every action. */
export function normalizeKeyEvent(event: KeyEventLike): NormalizedKeyEvent {
  const shift = Boolean(event.shiftKey);
  const mask = (event.ctrlKey ? 1 : 0) | (event.altKey ? 2 : 0) | (shift ? 4 : 0) | (event.metaKey ? 8 : 0);
  const place = codeName(event.code);
  const typed = keyName(event.key);
  const shiftedPunct = shift && typed !== "" && typed !== place && [...typed].length === 1 && !/^[a-z0-9]$/.test(typed);
  return { mask, place, typed, shiftedPunct };
}

export function strokeMatchesNormalized(stroke: KeyStroke, norm: NormalizedKeyEvent): boolean {
  const m = strokeModifierMask(stroke);
  if ((m & 11) !== (norm.mask & 11)) return false;
  if (stroke.key !== norm.place && stroke.key !== norm.typed) return false;
  if (m & 4) return Boolean(norm.mask & 4);
  if (!(norm.mask & 4)) return true;
  // "?" or "+" is the shifted character itself: Shift was how it was typed.
  return norm.shiftedPunct && stroke.key === norm.typed;
}

/** Whether `event` is `stroke`. */
export function strokeMatches(stroke: KeyStroke, event: KeyEventLike): boolean {
  return strokeMatchesNormalized(stroke, normalizeKeyEvent(event));
}

/** The stroke a recorder takes from a press; null for a lone modifier. */
export function strokeFromEvent(event: KeyEventLike): KeyStroke | null {
  if (isModifierOnly(event)) return null;
  const key = codeName(event.code) || keyName(event.key);
  if (!key) return null;
  return { key, ctrl: Boolean(event.ctrlKey), alt: Boolean(event.altKey), shift: Boolean(event.shiftKey), cmd: Boolean(event.metaKey) };
}

/** Electron's accelerator for a stroke ("CmdOrCtrl+Shift+T"); null when it
 *  has none. The App's menu takes the keys from here. */
export function electronAccelerator(stroke: KeyStroke, primary: "cmd" | "ctrl"): string | null {
  const names: Record<string, string> = {
    escape: "Escape", enter: "Return", tab: "Tab", space: "Space", backspace: "Backspace",
    delete: "Delete", insert: "Insert", up: "Up", down: "Down", left: "Left", right: "Right",
    home: "Home", end: "End", pageup: "PageUp", pagedown: "PageDown", "+": "Plus",
  };
  const key = names[stroke.key] ?? (/^f\d+$/.test(stroke.key) ? stroke.key.toUpperCase() : stroke.key.length === 1 ? stroke.key.toUpperCase() : null);
  if (!key) return null;
  const parts: string[] = [];
  if (stroke[primary]) parts.push("CmdOrCtrl");
  if (stroke.ctrl && primary !== "ctrl") parts.push("Ctrl");
  if (stroke.cmd && primary !== "cmd") parts.push("Super");
  if (stroke.alt) parts.push("Alt");
  if (stroke.shift) parts.push("Shift");
  return [...parts, key].join("+");
}
