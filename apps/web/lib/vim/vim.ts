/**
 * Vim keybindings for the prompt input: a pure state machine.
 *
 * Shared by the Web composer (components/chat/composer/input/markdown-editor.tsx)
 * and the terminal UI (apps/cli/src/components/PromptInput/PromptInput.tsx,
 * which imports this file). It has no imports and touches no DOM or terminal:
 * a host hands it the text, the cursor and one key, and gets back the new
 * text, cursor and state, plus whether it took the key. A key it does not
 * take (Enter, Escape in a quiet NORMAL mode, arrows, control chords) stays
 * with the host, so submitting, stopping a turn and the menus work as before.
 *
 * INSERT mode is the host's own editing; only Escape is taken there. NORMAL
 * mode takes every printable key. Supported: h j k l w b e W B E 0 ^ $ gg G
 * f F t T ; , · d c y with any motion, doubled (dd cc yy) and with the text
 * objects iw aw · x X s S D C Y r p P · i a I A o O · u Ctrl-r · `.` · counts.
 * Design and peer comparison: docs/reference/design/ui/composer/vim-mode.html.
 */

export type VimMode = "insert" | "normal";

export interface VimBuffer {
  text: string;
  /** UTF-16 offset into `text`. */
  cursor: number;
}

interface Register {
  text: string;
  /** Whole lines, pasted below / above the cursor's line. */
  linewise: boolean;
}

interface Change {
  /** The NORMAL-mode keys of the change, count included. */
  keys: string[];
  /** Text typed in INSERT mode after the keys (`cw…<Esc>`), else null. */
  inserted: string | null;
}

export interface VimState {
  readonly mode: VimMode;
  /** Keys of the NORMAL-mode command typed so far ("2d", "g", "ci"). */
  readonly pending: readonly string[];
  readonly register: Register | null;
  readonly undo: readonly VimBuffer[];
  readonly redo: readonly VimBuffer[];
  readonly lastChange: Change | null;
  readonly lastFind: { key: string; char: string } | null;
  /** While in INSERT mode: the buffer before the command that entered it,
   *  the buffer when typing began, and that command's keys. */
  readonly insert: { before: VimBuffer; start: VimBuffer; keys: string[] | null } | null;
}

export interface VimResult {
  state: VimState;
  buffer: VimBuffer;
  /** False: the host handles the key as it would without vim. */
  handled: boolean;
}

const UNDO_LIMIT = 100;

/** A fresh machine. Vim mode starts in INSERT, as Codex and Oh My Pi do. */
export function createVimState(): VimState {
  return {
    mode: "insert", pending: [], register: null, undo: [], redo: [],
    lastChange: null, lastFind: null, insert: null,
  };
}

/** After a submit or a draft switch: INSERT for the next message, with the
 *  register and the last change kept and the undo history dropped. */
export function resetVimState(state: VimState): VimState {
  return { ...createVimState(), register: state.register, lastChange: state.lastChange };
}

/** The label a host shows on the input. */
export function vimModeLabel(mode: VimMode): "NORMAL" | "INSERT" {
  return mode === "normal" ? "NORMAL" : "INSERT";
}

// ---------------------------------------------------------------- text --

const segmenter: { segment(text: string): Iterable<{ index: number; segment: string }> } | null =
  typeof Intl !== "undefined" && "Segmenter" in Intl
    ? new (Intl as unknown as { Segmenter: new (l?: string, o?: object) => { segment(t: string): Iterable<{ index: number; segment: string }> } })
      .Segmenter(undefined, { granularity: "grapheme" })
    : null;

function lineStart(text: string, pos: number): number {
  return text.lastIndexOf("\n", pos - 1) + 1;
}

function lineEnd(text: string, pos: number): number {
  const end = text.indexOf("\n", pos);
  return end < 0 ? text.length : end;
}

/** Grapheme boundaries of the line holding `pos`, start and end included. */
function boundaries(text: string, pos: number): number[] {
  const start = lineStart(text, pos);
  const end = lineEnd(text, pos);
  const line = text.slice(start, end);
  const out: number[] = [];
  if (segmenter) {
    for (const { index } of segmenter.segment(line)) out.push(start + index);
  } else {
    for (let i = 0; i < line.length; i += (line.codePointAt(i) ?? 0) > 0xffff ? 2 : 1) out.push(start + i);
  }
  out.push(end);
  return out;
}

/** Next character start on the same line (never past the line end). */
function nextChar(text: string, pos: number): number {
  for (const b of boundaries(text, pos)) if (b > pos) return b;
  return lineEnd(text, pos);
}

/** Previous character start on the same line (never before the line start). */
function prevChar(text: string, pos: number): number {
  let last = lineStart(text, pos);
  for (const b of boundaries(text, pos)) {
    if (b >= pos) break;
    last = b;
  }
  return last;
}

/** Where a NORMAL-mode cursor may rest: on a character, never after the
 *  last one of a non-empty line. */
function clampNormal(text: string, pos: number): number {
  const p = Math.max(0, Math.min(pos, text.length));
  const start = lineStart(text, p);
  const end = lineEnd(text, p);
  return p >= end && end > start ? prevChar(text, end) : p;
}

function lineIndex(text: string, pos: number): number {
  let n = 0;
  for (let i = text.indexOf("\n"); i >= 0 && i < pos; i = text.indexOf("\n", i + 1)) n++;
  return n;
}

function lineCount(text: string): number {
  let n = 1;
  for (let i = text.indexOf("\n"); i >= 0; i = text.indexOf("\n", i + 1)) n++;
  return n;
}

/** Start offset of line `index` (0-based, clamped). */
function lineAt(text: string, index: number): number {
  let pos = 0;
  for (let i = 0; i < index; i++) {
    const next = text.indexOf("\n", pos);
    if (next < 0) return pos;
    pos = next + 1;
  }
  return pos;
}

function firstNonBlank(text: string, pos: number): number {
  const end = lineEnd(text, pos);
  let p = lineStart(text, pos);
  while (p < end && (text[p] === " " || text[p] === "\t")) p++;
  return p;
}

const SPACE = 0;
const WORD = 1;
const PUNCT = 2;

function charClass(text: string, pos: number, big: boolean): number {
  const ch = String.fromCodePoint(text.codePointAt(pos) ?? 32);
  if (/\s/u.test(ch)) return SPACE;
  if (big) return WORD;
  return /[\p{L}\p{N}\p{M}_]/u.test(ch) ? WORD : PUNCT;
}

function step(text: string, pos: number): number {
  return pos + ((text.codePointAt(pos) ?? 0) > 0xffff ? 2 : 1);
}

function stepBack(text: string, pos: number): number {
  const prev = pos - 1;
  return prev > 0 && /[\udc00-\udfff]/.test(text[prev] ?? "") ? prev - 1 : prev;
}

/** `w` / `W`: start of the next word; an empty line counts as one. */
function wordForward(text: string, pos: number, big: boolean): number {
  const n = text.length;
  let p = pos;
  if (p >= n) return n;
  const cls = charClass(text, p, big);
  if (cls !== SPACE) while (p < n && charClass(text, p, big) === cls) p = step(text, p);
  while (p < n && charClass(text, p, big) === SPACE) {
    if (text[p] === "\n" && text[p + 1] === "\n") return p + 1;
    p = step(text, p);
  }
  return p;
}

/** `e` / `E`: last character of this or the next word. */
function wordEnd(text: string, pos: number, big: boolean): number {
  const n = text.length;
  let p = step(text, pos);
  while (p < n && charClass(text, p, big) === SPACE) p = step(text, p);
  if (p >= n) return Math.max(pos, stepBack(text, n));
  const cls = charClass(text, p, big);
  let next = step(text, p);
  while (next < n && charClass(text, next, big) === cls) {
    p = next;
    next = step(text, p);
  }
  return p;
}

/** `b` / `B`: start of this or the previous word. */
function wordBackward(text: string, pos: number, big: boolean): number {
  if (pos <= 0) return 0;
  let p = stepBack(text, pos);
  while (p > 0 && charClass(text, p, big) === SPACE) {
    if (text[p] === "\n" && text[p - 1] === "\n") return p;
    p = stepBack(text, p);
  }
  const cls = charClass(text, p, big);
  while (p > 0 && charClass(text, stepBack(text, p), big) === cls) p = stepBack(text, p);
  return p;
}

// ------------------------------------------------------------- motions --

type Kind = "exclusive" | "inclusive" | "linewise";

interface Motion {
  pos: number;
  kind: Kind;
  /** Linewise range start when it differs from the cursor's line (gg). */
  from?: number;
}

const MOTION_KEYS = new Set(["h", "l", "j", "k", "w", "W", "b", "B", "e", "E", "0", "^", "$", "G", "Backspace", " ", ";", ","]);
const FIND_KEYS = new Set(["f", "F", "t", "T"]);

function find(text: string, pos: number, key: string, char: string, count: number, again = false): Motion | null {
  const start = lineStart(text, pos);
  const end = lineEnd(text, pos);
  const forward = key === "f" || key === "t";
  let p = pos;
  for (let i = 0; i < count; i++) {
    // A till stops beside its target; repeating it (`;`) looks past that one.
    const skip = again && i === 0 && (key === "t" || key === "T") ? 1 : 0;
    const from = forward ? p + 1 + skip : p - 1 - skip;
    if (forward ? from >= end : from < start) return null;
    const hit = forward ? text.indexOf(char, from) : text.lastIndexOf(char, from);
    if (hit < 0 || (forward ? hit >= end : hit < start)) return null;
    p = hit;
  }
  if (key === "t") return { pos: p - 1, kind: "inclusive" };
  if (key === "T") return { pos: p + char.length, kind: "exclusive" };
  return { pos: p, kind: forward ? "inclusive" : "exclusive" };
}

function motion(
  state: VimState, text: string, pos: number, key: string, count: number, hasCount: boolean,
): { motion: Motion | null; lastFind?: VimState["lastFind"] } {
  switch (key) {
    case "h":
    case "Backspace": {
      let p = pos;
      for (let i = 0; i < count; i++) p = prevChar(text, p);
      return { motion: p === pos ? null : { pos: p, kind: "exclusive" } };
    }
    case "l":
    case " ": {
      let p = pos;
      for (let i = 0; i < count; i++) p = nextChar(text, p);
      return { motion: p === pos ? null : { pos: p, kind: "exclusive" } };
    }
    case "j":
    case "k": {
      const line = lineIndex(text, pos);
      const target = key === "j" ? Math.min(lineCount(text) - 1, line + count) : Math.max(0, line - count);
      if (target === line) return { motion: null };
      const start = lineAt(text, target);
      const column = pos - lineStart(text, pos);
      return { motion: { pos: Math.min(start + column, lineEnd(text, start)), kind: "linewise" } };
    }
    case "w":
    case "W": {
      let p = pos;
      for (let i = 0; i < count; i++) p = wordForward(text, p, key === "W");
      return { motion: p === pos ? null : { pos: p, kind: "exclusive" } };
    }
    case "e":
    case "E": {
      let p = pos;
      for (let i = 0; i < count; i++) p = wordEnd(text, p, key === "E");
      return { motion: { pos: p, kind: "inclusive" } };
    }
    case "b":
    case "B": {
      let p = pos;
      for (let i = 0; i < count; i++) p = wordBackward(text, p, key === "B");
      return { motion: p === pos ? null : { pos: p, kind: "exclusive" } };
    }
    case "0":
      return { motion: { pos: lineStart(text, pos), kind: "exclusive" } };
    case "^":
      return { motion: { pos: firstNonBlank(text, pos), kind: "exclusive" } };
    case "$": {
      const line = Math.min(lineCount(text) - 1, lineIndex(text, pos) + count - 1);
      return { motion: { pos: lineEnd(text, lineAt(text, line)), kind: "exclusive" } };
    }
    case "G":
    case "gg": {
      const last = lineCount(text) - 1;
      const target = hasCount ? Math.min(last, count - 1) : key === "G" ? last : 0;
      return { motion: { pos: firstNonBlank(text, lineAt(text, target)), kind: "linewise" } };
    }
    case ";":
    case ",": {
      const last = state.lastFind;
      if (!last) return { motion: null };
      const flip: Record<string, string> = { f: "F", F: "f", t: "T", T: "t" };
      return { motion: find(text, pos, key === ";" ? last.key : flip[last.key]!, last.char, count, true) };
    }
  }
  return { motion: null };
}

/** `iw` / `aw` / `iW` / `aW`: the word (or blank run) under the cursor;
 *  `a` adds the blanks after it, or before it at the end of a line. */
function textObject(text: string, pos: number, around: boolean, big: boolean): [number, number] | null {
  const start = lineStart(text, pos);
  const end = lineEnd(text, pos);
  if (start === end) return null;
  const cls = charClass(text, pos, big);
  let from = pos;
  let to = step(text, pos);
  while (from > start && charClass(text, stepBack(text, from), big) === cls) from = stepBack(text, from);
  while (to < end && charClass(text, to, big) === cls) to = step(text, to);
  if (around && cls !== SPACE) {
    const before = to;
    while (to < end && charClass(text, to, big) === SPACE) to = step(text, to);
    if (to === before) while (from > start && charClass(text, stepBack(text, from), big) === SPACE) from = stepBack(text, from);
  }
  return [from, to];
}

// ------------------------------------------------------------ the core --

interface Work {
  state: VimState;
  text: string;
  cursor: number;
}

function snapshot(w: Work): VimBuffer {
  return { text: w.text, cursor: w.cursor };
}

function pushUndo(state: VimState, before: VimBuffer): VimState {
  const undo = [...state.undo, before].slice(-UNDO_LIMIT);
  return { ...state, undo, redo: [] };
}

function done(w: Work, handled = true): VimResult {
  return { state: { ...w.state, pending: [] }, buffer: { text: w.text, cursor: w.cursor }, handled };
}

function enterInsert(w: Work, before: VimBuffer, keys: string[] | null, at: number): VimResult {
  w.cursor = at;
  w.state = { ...w.state, mode: "insert", pending: [], insert: { before, start: snapshot(w), keys } };
  return { state: w.state, buffer: snapshot(w), handled: true };
}

/** A NORMAL-mode edit: keep the undo point and the change for `.`. */
function changed(w: Work, before: VimBuffer, keys: string[], replaying: boolean): VimResult {
  if (w.text !== before.text) w.state = pushUndo(w.state, before);
  if (!replaying) w.state = { ...w.state, lastChange: { keys, inserted: null } };
  w.cursor = clampNormal(w.text, w.cursor);
  return done(w);
}

function setRegister(w: Work, text: string, linewise: boolean): void {
  w.state = { ...w.state, register: { text, linewise } };
}

/** Lines `first`..`last` (0-based) as a range, the newline that joins them
 *  to the rest included. */
function linesRange(text: string, first: number, last: number): { from: number; to: number; body: string } {
  const from = lineAt(text, first);
  const end = lineEnd(text, lineAt(text, last));
  const body = text.slice(from, end);
  if (end < text.length) return { from, to: end + 1, body };
  return { from: from > 0 ? from - 1 : 0, to: end, body };
}

function operate(
  w: Work, op: string, range: { from: number; to: number; linewise: boolean; first?: number; last?: number },
  keys: string[], replaying: boolean,
): VimResult {
  const before = snapshot(w);
  if (range.linewise) {
    const first = range.first!;
    const last = range.last!;
    const lines = linesRange(w.text, first, last);
    setRegister(w, lines.body, true);
    if (op === "y") return done(w);
    if (op === "c") {
      const from = lineAt(w.text, first);
      const to = lineEnd(w.text, lineAt(w.text, last));
      w.text = w.text.slice(0, from) + w.text.slice(to);
      return enterInsert(w, before, keys, from);
    }
    w.text = w.text.slice(0, lines.from) + w.text.slice(lines.to);
    // The cursor goes to the line that took the deleted lines' place.
    w.cursor = firstNonBlank(w.text, lineAt(w.text, Math.min(first, lineCount(w.text) - 1)));
    return changed(w, before, keys, replaying);
  }
  const { from, to } = range;
  setRegister(w, w.text.slice(from, to), false);
  if (op === "y") {
    w.cursor = clampNormal(w.text, from);
    return done(w);
  }
  w.text = w.text.slice(0, from) + w.text.slice(to);
  if (op === "c") return enterInsert(w, before, keys, from);
  w.cursor = from;
  return changed(w, before, keys, replaying);
}

function paste(w: Work, after: boolean, count: number, keys: string[], replaying: boolean): VimResult {
  const reg = w.state.register;
  if (!reg || !reg.text && !reg.linewise) return done(w);
  const before = snapshot(w);
  if (reg.linewise) {
    const block = Array(count).fill(reg.text).join("\n");
    if (after) {
      const end = lineEnd(w.text, w.cursor);
      w.text = w.text.slice(0, end) + "\n" + block + w.text.slice(end);
      w.cursor = firstNonBlank(w.text, end + 1);
    } else {
      const start = lineStart(w.text, w.cursor);
      w.text = w.text.slice(0, start) + block + "\n" + w.text.slice(start);
      w.cursor = firstNonBlank(w.text, start);
    }
    return changed(w, before, keys, replaying);
  }
  const block = reg.text.repeat(count);
  const at = after && w.cursor < lineEnd(w.text, w.cursor) ? nextChar(w.text, w.cursor) : w.cursor;
  w.text = w.text.slice(0, at) + block + w.text.slice(at);
  // The cursor ends on the last pasted character, or at the paste's start
  // when it spans lines.
  w.cursor = block.includes("\n") ? at : prevChar(w.text, at + block.length);
  return changed(w, before, keys, replaying);
}

function parseCount(digits: string): number {
  return digits ? Math.min(9999, parseInt(digits, 10)) : 1;
}

/**
 * Run one NORMAL-mode key. `pending` holds the command so far; the grammar
 * is [count] (operator [count] (motion | operator | text object) | command).
 */
function normalKey(w: Work, key: string, replaying: boolean): VimResult {
  const keys = [...w.state.pending, key];
  const keep = (): VimResult => {
    w.state = { ...w.state, pending: keys };
    return { state: w.state, buffer: snapshot(w), handled: true };
  };

  // Split the pending keys: count1, operator, count2, prefix.
  let i = 0;
  let count1 = "";
  while (i < keys.length - 1 && /^[0-9]$/.test(keys[i]!) && !(count1 === "" && keys[i] === "0")) count1 += keys[i++];
  let op = "";
  if (i < keys.length - 1 && "dcy".includes(keys[i]!) && keys[i]!.length === 1) op = keys[i++]!;
  let count2 = "";
  while (op && i < keys.length - 1 && /^[0-9]$/.test(keys[i]!) && !(count2 === "" && keys[i] === "0")) count2 += keys[i++];
  const prefix = i < keys.length - 1 ? keys.slice(i, keys.length - 1).join("") : "";
  const hasCount = count1 !== "" || count2 !== "";
  const count = parseCount(count1) * parseCount(count2);

  if (key === "Escape") {
    if (w.state.pending.length === 0) return done(w, false);
    return done(w);
  }
  if (key === "Enter") return done(w, false);

  // Waiting for the character of f F t T r.
  if (prefix && FIND_KEYS.has(prefix)) {
    if ([...key].length !== 1 && key !== " ") return done(w);
    const found = find(w.text, w.cursor, prefix, key, count);
    w.state = { ...w.state, lastFind: { key: prefix, char: key } };
    if (!found) return done(w);
    return applyMotion(w, op, found, keys, replaying);
  }
  if (prefix === "r") {
    if ([...key].length !== 1) return done(w);
    const end = lineEnd(w.text, w.cursor);
    let to = w.cursor;
    for (let n = 0; n < count; n++) {
      if (to >= end) return done(w);
      to = nextChar(w.text, to);
    }
    const before = snapshot(w);
    w.text = w.text.slice(0, w.cursor) + key.repeat(count) + w.text.slice(to);
    w.cursor = w.cursor + key.length * (count - 1);
    return changed(w, before, keys, replaying);
  }
  if (prefix === "g") {
    if (key !== "g") return done(w);
    return applyMotion(w, op, motion(w.state, w.text, w.cursor, "gg", count, hasCount).motion, keys, replaying);
  }
  if (op && (prefix === "i" || prefix === "a")) {
    if (key !== "w" && key !== "W") return done(w);
    const range = textObject(w.text, w.cursor, prefix === "a", key === "W");
    if (!range) return done(w);
    return operate(w, op, { from: range[0], to: range[1], linewise: false }, keys, replaying);
  }
  if (prefix) return done(w);

  // Counts.
  if (/^[1-9]$/.test(key) || (key === "0" && (op ? count2 : count1) !== "")) return keep();

  if (op) {
    if (key === op) {
      const first = lineIndex(w.text, w.cursor);
      const last = Math.min(lineCount(w.text) - 1, first + count - 1);
      return operate(w, op, { from: 0, to: 0, linewise: true, first, last }, keys, replaying);
    }
    if (key === "i" || key === "a" || key === "g" || FIND_KEYS.has(key)) return keep();
    if (!MOTION_KEYS.has(key)) return done(w);
    // `cw` on a word changes to its end, as Vim does.
    let motionKey = key;
    if (op === "c" && (key === "w" || key === "W") && charClass(w.text, w.cursor, false) !== SPACE && w.cursor < w.text.length) {
      motionKey = key === "w" ? "e" : "E";
      const m = motion(w.state, w.text, w.cursor, motionKey, count, hasCount).motion;
      return applyMotion(w, op, m, keys, replaying);
    }
    return applyMotion(w, op, motion(w.state, w.text, w.cursor, motionKey, count, hasCount).motion, keys, replaying);
  }

  if (MOTION_KEYS.has(key)) return applyMotion(w, "", motion(w.state, w.text, w.cursor, key, count, hasCount).motion, keys, replaying);

  const before = snapshot(w);
  const start = lineStart(w.text, w.cursor);
  const end = lineEnd(w.text, w.cursor);
  switch (key) {
    case "d":
    case "c":
    case "y":
    case "g":
    case "r":
    case "f":
    case "F":
    case "t":
    case "T":
      return keep();
    case "i":
      return enterInsert(w, before, keys, w.cursor);
    case "a":
      return enterInsert(w, before, keys, w.cursor < end ? nextChar(w.text, w.cursor) : w.cursor);
    case "I":
      return enterInsert(w, before, keys, firstNonBlank(w.text, w.cursor));
    case "A":
      return enterInsert(w, before, keys, end);
    case "o":
      w.text = w.text.slice(0, end) + "\n" + w.text.slice(end);
      return enterInsert(w, before, keys, end + 1);
    case "O":
      w.text = w.text.slice(0, start) + "\n" + w.text.slice(start);
      return enterInsert(w, before, keys, start);
    case "x":
    case "s": {
      if (start === end && key === "x") return done(w);
      let to = w.cursor;
      for (let n = 0; n < count && to < end; n++) to = nextChar(w.text, to);
      return operate(w, key === "x" ? "d" : "c", { from: w.cursor, to, linewise: false }, keys, replaying);
    }
    case "X": {
      let from = w.cursor;
      for (let n = 0; n < count && from > start; n++) from = prevChar(w.text, from);
      if (from === w.cursor) return done(w);
      return operate(w, "d", { from, to: w.cursor, linewise: false }, keys, replaying);
    }
    case "D":
    case "C": {
      const target = motion(w.state, w.text, w.cursor, "$", count, hasCount).motion!;
      return operate(w, key === "D" ? "d" : "c", { from: w.cursor, to: target.pos, linewise: false }, keys, replaying);
    }
    case "S":
    case "Y": {
      const first = lineIndex(w.text, w.cursor);
      const last = Math.min(lineCount(w.text) - 1, first + count - 1);
      return operate(w, key === "S" ? "c" : "y", { from: 0, to: 0, linewise: true, first, last }, keys, replaying);
    }
    case "p":
    case "P":
      return paste(w, key === "p", count, keys, replaying);
    case "u":
    case "ctrl+r": {
      let from = [...(key === "u" ? w.state.undo : w.state.redo)];
      let other = [...(key === "u" ? w.state.redo : w.state.undo)];
      if (!from.length) return done(w);
      for (let n = 0; n < count && from.length; n++) {
        other = [...other, snapshot(w)];
        const target = from[from.length - 1]!;
        from = from.slice(0, -1);
        w.text = target.text;
        w.cursor = target.cursor;
      }
      w.state = key === "u" ? { ...w.state, undo: from, redo: other } : { ...w.state, redo: from, undo: other };
      w.cursor = clampNormal(w.text, w.cursor);
      return done(w);
    }
    case ".":
      return repeat(w, count1 !== "" ? count : null);
  }
  // Any other printable key does nothing in NORMAL mode; it is not typed.
  return done(w);
}

function applyMotion(w: Work, op: string, m: Motion | null, keys: string[], replaying: boolean): VimResult {
  if (!m) return done(w);
  if (!op) {
    w.cursor = clampNormal(w.text, m.pos);
    return done(w);
  }
  if (m.kind === "linewise") {
    const a = lineIndex(w.text, w.cursor);
    const b = lineIndex(w.text, m.pos);
    return operate(w, op, { from: 0, to: 0, linewise: true, first: Math.min(a, b), last: Math.max(a, b) }, keys, replaying);
  }
  let from = Math.min(w.cursor, m.pos);
  let to = Math.max(w.cursor, m.pos);
  if (m.kind === "inclusive" && to < w.text.length) to = Math.max(step(w.text, to), nextChar(w.text, to));
  // An exclusive motion that ends at the start of a later line stops at the
  // end of the line before (`dw` on the last word keeps the line break).
  if (m.kind === "exclusive" && to > from && lineStart(w.text, to) === to && lineIndex(w.text, to) > lineIndex(w.text, from)) {
    to -= 1;
  }
  if (to < from) from = to;
  return operate(w, op, { from, to, linewise: false }, keys, replaying);
}

/** `.`: run the last change again; a count replaces its own. */
function repeat(w: Work, count: number | null): VimResult {
  const last = w.state.lastChange;
  if (!last) return done(w);
  let keys = last.keys;
  if (count !== null) {
    let i = 0;
    while (i < keys.length && /^[0-9]$/.test(keys[i]!)) i++;
    keys = [...String(count).split(""), ...keys.slice(i)];
  }
  const saved = w.state.lastChange;
  w.state = { ...w.state, pending: [] };
  let result: VimResult = { state: w.state, buffer: snapshot(w), handled: true };
  for (const key of keys) {
    w.state = result.state;
    w.text = result.buffer.text;
    w.cursor = result.buffer.cursor;
    result = normalKey(w, key, true);
  }
  if (result.state.mode === "insert" && result.state.insert) {
    const at = result.buffer.cursor;
    const inserted = last.inserted ?? "";
    const text = result.buffer.text.slice(0, at) + inserted + result.buffer.text.slice(at);
    const before = result.state.insert.before;
    const back = at + inserted.length;
    const state = pushUndo({ ...result.state, mode: "normal", insert: null, pending: [] }, before);
    return { state: { ...state, lastChange: saved }, buffer: { text, cursor: clampNormal(text, back > lineStart(text, back) ? prevChar(text, back) : back) }, handled: true };
  }
  return { ...result, state: { ...result.state, lastChange: saved } };
}

/** What INSERT mode typed since `start`, when it is one insertion. */
function insertedText(start: VimBuffer, now: VimBuffer): string | null {
  const a = start.text;
  const b = now.text;
  let p = 0;
  while (p < a.length && p < b.length && a[p] === b[p]) p++;
  let s = 0;
  while (s < a.length - p && s < b.length - p && a[a.length - 1 - s] === b[b.length - 1 - s]) s++;
  if (a.length - s !== p) return null;
  return b.slice(p, b.length - s);
}

/**
 * One key. `key` is a single printable character (`"d"`, `"G"`, `" "`), or
 * `"Escape"`, `"Enter"`, `"Backspace"` or `"ctrl+r"`; hosts pass nothing
 * else (arrows, Tab and other chords stay with them).
 */
export function vimKey(state: VimState, buffer: VimBuffer, key: string): VimResult {
  const w: Work = { state, text: buffer.text, cursor: Math.max(0, Math.min(buffer.cursor, buffer.text.length)) };
  if (state.mode === "insert") {
    if (key !== "Escape") return { state, buffer, handled: false };
    let next: VimState = { ...state, mode: "normal", pending: [], insert: null };
    const insert = state.insert;
    const before = insert?.before ?? insert?.start ?? null;
    if (before && before.text !== w.text) next = pushUndo(next, before);
    if (insert?.keys) {
      const typed = insertedText(insert.start, snapshot(w));
      next = { ...next, lastChange: { keys: insert.keys, inserted: typed ?? "" } };
    }
    // Leaving INSERT puts the cursor on the character before it, as Vim does.
    const cursor = w.cursor > lineStart(w.text, w.cursor) ? prevChar(w.text, w.cursor) : w.cursor;
    return { state: next, buffer: { text: w.text, cursor: clampNormal(w.text, cursor) }, handled: true };
  }
  return normalKey(w, key, false);
}

/** INSERT mode entered by the host rather than a vim command (the first
 *  Escape after enabling uses this baseline for undo). */
export function vimInsertBaseline(state: VimState, buffer: VimBuffer): VimState {
  if (state.mode !== "insert" || state.insert) return state;
  return { ...state, insert: { before: buffer, start: buffer, keys: null } };
}
