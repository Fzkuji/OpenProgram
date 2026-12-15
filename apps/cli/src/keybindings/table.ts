/**
 * The terminal UI's keyboard actions and how a terminal key press is read.
 *
 * The actions, their ids and default keys are the one table every surface
 * shares (openprogram/state/user/keybinding_actions.json, read through the Web's
 * apps/web/lib/keybindings/core.ts, which esbuild bundles in as it does the
 * Vim state machine); this file adds only the terminal's key names. In a
 * terminal `mod` is Ctrl and `cmd` is the Super key (it arrives only over the
 * kitty keyboard protocol). Handlers ask `matches(action, input, key)`
 * instead of testing raw keys, so the help, the file and the behaviour
 * cannot drift. See docs/reference/design/ui/keybindings.html.
 */
import {
  actionsFor,
  formatTerminal,
  parseStroke,
  type ActionDef,
  type KeyStroke,
  type Platform,
} from '../../../web/lib/keybindings/core';
import type { Key } from '../runtime/ink/events/input-event.js';

export type { ActionDef, KeyStroke } from '../../../web/lib/keybindings/core';

export const ACTIONS: readonly ActionDef[] = actionsFor(['tui']);
export const ACTION_IDS = new Set(ACTIONS.map((a) => a.id));

export function terminalPlatform(platform: NodeJS.Platform = process.platform): Platform {
  return platform === 'darwin' ? 'mac' : platform === 'win32' ? 'windows' : 'linux';
}

/** `ctrl+shift+x` → a stroke (`mod` is Ctrl here); null when unreadable. */
export function parseKey(raw: string): KeyStroke | null {
  return parseStroke(raw, 'ctrl');
}

/** Ctrl+C stops a turn and exits; no file can take it. */
export const RESERVED_STROKES: KeyStroke[] = [parseKey('ctrl+c')!];

const NAMED = new Set([
  'escape', 'enter', 'tab', 'space', 'backspace', 'delete', 'insert',
  'up', 'down', 'left', 'right', 'home', 'end', 'pageup', 'pagedown',
]);

/** The key name a terminal key press carries, in the table's terms. */
export function eventName(input: string, key: Key): string {
  if (key.escape) return 'escape';
  if (key.return) return 'enter';
  if (key.tab) return 'tab';
  if (key.upArrow) return 'up';
  if (key.downArrow) return 'down';
  if (key.leftArrow) return 'left';
  if (key.rightArrow) return 'right';
  if (key.backspace) return 'backspace';
  if (key.delete) return 'delete';
  if (key.home) return 'home';
  if (key.end) return 'end';
  if (key.pageUp) return 'pageup';
  if (key.pageDown) return 'pagedown';
  if (input === ' ') return 'space';
  return input.toLowerCase();
}

export function keyMatches(stroke: KeyStroke, input: string, key: Key): boolean {
  if (eventName(input, key) !== stroke.key) return false;
  if (stroke.ctrl !== key.ctrl) return false;
  if (stroke.cmd !== Boolean(key.super)) return false;
  // Escape always carries `meta` in this runtime, so alt only counts
  // when the stroke asks for it on a non-escape key.
  const alt = stroke.key === 'escape' ? false : key.meta;
  if (stroke.alt !== alt) return false;
  // Uppercase letters set shift on their own; a printable key without
  // shift (like "?") matches whatever shift its character needed.
  if (stroke.shift && !key.shift) return false;
  if (!stroke.shift && key.shift && NAMED.has(stroke.key)) return false;
  return true;
}

/** The stroke a terminal key press is, for recording a new binding; null
 *  for a press that is not one key (a paste, a mouse wheel). */
export function strokeOf(input: string, key: Key): KeyStroke | null {
  if (key.wheelUp || key.wheelDown) return null;
  const name = eventName(input, key);
  if (!NAMED.has(name) && [...name].length !== 1) return null;
  const symbol = !NAMED.has(name) && !/^[a-z0-9]$/.test(name) && !key.ctrl && !key.meta;
  return {
    key: name,
    ctrl: key.ctrl,
    alt: name === 'escape' ? false : key.meta,
    // "?" carries the shift its character needed; the key is the character.
    shift: symbol ? false : key.shift,
    cmd: Boolean(key.super),
  };
}

export function formatKey(stroke: KeyStroke): string {
  return formatTerminal([stroke]);
}
