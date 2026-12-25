/**
 * Defaults plus the person's changes from `<state dir>/keybindings.json`,
 * the file the Web UI and the desktop App read and write too.
 *
 * The file is a flat object, `{ "app.toolsExpand": "ctrl+t" }`; a value may
 * be one key, a list of keys, `"none"` to switch the action off, or a chord
 * of two keys (`"ctrl+x ctrl+e"`). The rules are the shared core's
 * (apps/web/lib/keybindings/core.ts): a key the person binds is taken from
 * default actions in an overlapping context, two of their own on one key are
 * reported, and an id another surface owns is left alone. A problem never
 * stops the TUI: each one is a warning line and the rest still applies.
 */
import { existsSync, mkdirSync, readFileSync, renameSync, writeFileSync } from 'fs';
import { dirname, join } from 'path';
import { tuiStateDir } from '../utils/stateDir.js';
import type { Key } from '../runtime/ink/events/input-event.js';
import {
  actionFires,
  applyChanges,
  chordStart,
  defaultBindings as coreDefaults,
  formatTerminal,
  livePending,
  parseSequence,
  newChordState,
  planAssign,
  resolveBindings as coreResolve,
  type KeySequence,
  type KeyStroke,
  type Overrides,
  type ResolvedBindings as CoreResolved,
} from '../../../web/lib/keybindings/core';
import { ACTIONS, RESERVED_STROKES, keyMatches, terminalPlatform } from './table.js';
import { tr } from '../i18n.js';

export interface ResolvedBindings extends CoreResolved {
  /** The file the overrides came from, when it exists. */
  source?: string;
}

export const KEYBINDINGS_FILE = 'keybindings.json';

export function keybindingsPath(stateDir: string = tuiStateDir()): string {
  return join(stateDir, KEYBINDINGS_FILE);
}

const options = () => ({
  surfaces: ['tui' as const],
  platform: terminalPlatform(),
  primary: 'ctrl' as const,
  reservedStrokes: RESERVED_STROKES,
  text: tr,
});

export function defaultBindings(): ResolvedBindings {
  return coreDefaults(options());
}

export function resolveBindings(overrides: unknown): ResolvedBindings {
  const resolved: ResolvedBindings = coreResolve(overrides, options());
  for (const conflict of resolved.conflicts) {
    resolved.warnings.push(
      tr(`keybindings: ${formatTerminal(parseSequence(conflict.keys, "ctrl") ?? [])} is bound to both "${conflict.actions[0]}" and "${conflict.actions[1]}"`, `键盘快捷键：${formatTerminal(parseSequence(conflict.keys, "ctrl") ?? [])} 同时绑定到“${conflict.actions[0]}”和“${conflict.actions[1]}”`),
    );
  }
  return resolved;
}

/** The file's object; `{}` when it is missing. Throws on bad JSON. */
export function readOverrides(path: string = keybindingsPath()): Overrides {
  if (!existsSync(path)) return {};
  const parsed = JSON.parse(readFileSync(path, 'utf8').replace(/^﻿/, ''));
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    throw new Error(tr('the file must hold one object of action → key', '文件必须包含一个“操作 → 按键”的对象'));
  }
  return parsed as Overrides;
}

/** Read and resolve the config file; a missing file is the defaults. */
export function loadBindings(path: string = keybindingsPath()): ResolvedBindings {
  if (!existsSync(path)) return defaultBindings();
  let parsed: unknown;
  try {
    parsed = JSON.parse(readFileSync(path, 'utf8').replace(/^﻿/, ''));
  } catch (error) {
    const resolved = defaultBindings();
    resolved.warnings.push(tr(`keybindings: ${path} is not valid JSON (${(error as Error).message})`, `键盘快捷键：${path} 不是有效的 JSON（${(error as Error).message}）`));
    resolved.source = path;
    return resolved;
  }
  const resolved = resolveBindings(parsed);
  resolved.source = path;
  return resolved;
}

/** Write `changes` (an entry per action; null = back to the default) into
 *  the file, keeping every other entry. Refuses a file it cannot read. */
export function writeChanges(
  changes: Record<string, string | string[] | null>,
  path: string = keybindingsPath(),
): void {
  const next = applyChanges(readOverrides(path), changes);
  mkdirSync(dirname(path), { recursive: true });
  const temp = `${path}.${process.pid}.tmp`;
  writeFileSync(temp, `${JSON.stringify(next, null, 2)}\n`, { mode: 0o600 });
  renameSync(temp, path);
}

/** Give `actionId` exactly `sequences` in the file (the person's other
 *  bindings on the key lose it), as the Web settings page does. */
export function assignKeys(
  bindings: ResolvedBindings,
  actionId: string,
  sequences: KeySequence[],
  path: string = keybindingsPath(),
): void {
  writeChanges(planAssign(bindings, readOverrides(path), actionId, sequences), path);
}

// A chord's first key waits for the second. Every handler asks about the
// same key object for one press, so the press is read once, the first time
// any handler sees it, and the answer is kept for the others.
const chord = newChordState();
const pendingFor = new WeakMap<Key, KeyStroke | null>();

function pendingAt(bindings: ResolvedBindings, input: string, key: Key): KeyStroke | null {
  if (pendingFor.has(key)) return pendingFor.get(key)!;
  const now = Date.now();
  const pending = livePending(chord, now);
  const test = (stroke: KeyStroke) => keyMatches(stroke, input, key);
  const starts = pending ? null : chordStart(bindings, test);
  chord.pending = starts;
  chord.at = now;
  pendingFor.set(key, pending);
  return pending;
}

export function bindingMatches(
  bindings: ResolvedBindings,
  action: string,
  input: string,
  key: Key,
): boolean {
  const pending = pendingAt(bindings, input, key);
  return actionFires(bindings, action, (stroke) => keyMatches(stroke, input, key), pending);
}

/** "ctrl+o", "enter / e", or "" when the action is switched off. */
export function bindingLabel(bindings: ResolvedBindings, action: string): string {
  return (bindings.byAction[action] ?? []).map(formatTerminal).join(' / ');
}

/** The rows `?` and /keybindings show: every action with its active keys. */
export function helpRows(bindings: ResolvedBindings): Array<{
  id: string; keys: string; description: string; changed: boolean; reserved: boolean;
}> {
  return ACTIONS.map((a) => ({
    id: a.id,
    keys: bindingLabel(bindings, a.id) || 'off',
    description: a.title.en,
    changed: bindings.overridden.has(a.id),
    reserved: Boolean(a.reserved),
  }));
}
