/**
 * Recording a shortcut on the Settings page, as a pure state machine.
 *
 * Click a binding: it records. The next key held with a modifier waits a
 * moment for a second one (a chord, as VS Code and Claude Code record
 * them); without a modifier, or for a menu or hold action, the first key
 * is the shortcut. Esc cancels. A key another action has goes to
 * `conflict`, which the row shows on the control until the person takes
 * the key (Replace) or cancels.
 */
import { CHORD_TIMEOUT_MS, hasModifier, type KeySequence, type KeyStroke } from "./core.ts";

export type RecordMode = "replace" | "add";

export type RecorderState =
  | { status: "idle" }
  | { status: "recording"; mode: RecordMode; first: KeyStroke | null }
  | { status: "conflict"; mode: RecordMode; sequence: KeySequence; clashes: string[] };

export type RecorderEvent =
  | { type: "start"; mode: RecordMode }
  | { type: "key"; stroke: KeyStroke }
  | { type: "escape" }
  | { type: "timeout" }
  | { type: "cancel" }
  | { type: "clash"; sequence: KeySequence; clashes: string[] };

export interface RecorderResult {
  state: RecorderState;
  /** A finished shortcut, for the page to check and save. */
  done?: KeySequence;
}

export const IDLE: RecorderState = { status: "idle" };

/** How long a chord's first key waits for its second. */
export const RECORD_CHORD_WAIT_MS = Math.min(1000, CHORD_TIMEOUT_MS);

export function recorderStep(state: RecorderState, event: RecorderEvent, allowChord: boolean): RecorderResult {
  if (event.type === "start") return { state: { status: "recording", mode: event.mode, first: null } };
  if (event.type === "cancel") return { state: IDLE };
  if (event.type === "clash") {
    const mode = state.status === "idle" ? "replace" : state.mode;
    return { state: { status: "conflict", mode, sequence: event.sequence, clashes: event.clashes } };
  }
  if (state.status !== "recording") return { state };
  if (event.type === "escape") return { state: IDLE };
  if (event.type === "timeout") {
    return state.first ? { state: IDLE, done: [state.first] } : { state };
  }
  if (state.first) return { state: IDLE, done: [state.first, event.stroke] };
  if (allowChord && hasModifier(event.stroke)) return { state: { ...state, first: event.stroke } };
  return { state: IDLE, done: [event.stroke] };
}
