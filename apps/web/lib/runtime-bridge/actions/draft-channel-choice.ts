import {
  readSessionDraftState,
  updateSessionDraftState,
} from "@/lib/chat/send/session-draft-persistence";
import { runtimeState } from "../state";

export interface PendingChannelChoice {
  channel: string | null;
  account_id: string | null;
}

/** Where the pending choices live. Production uses the module-level
 *  `draftChannelChoiceHost`; the check scripts pass their own plain
 *  object to keep each scenario isolated. */
export interface DraftChannelChoiceHost {
  _pendingChannelChoice?: PendingChannelChoice | null;
  __pendingChannelChoices?: Record<string, PendingChannelChoice>;
}

function persistChoices(choices: Record<string, PendingChannelChoice>): void {
  updateSessionDraftState((state) => ({
    ...state,
    draftChannelChoices: choices,
  }));
}

/** The app's single choice host, seeded from persisted draft state.
 *  `_pendingChannelChoice` is backed by `runtimeState` so that
 *  `ui.ts:refreshStatusSource`, which reads it there, sees the writes. */
export const draftChannelChoiceHost: DraftChannelChoiceHost = {
  __pendingChannelChoices:
    typeof window === "undefined"
      ? {}
      : readSessionDraftState().draftChannelChoices,
  get _pendingChannelChoice(): PendingChannelChoice | null {
    return (runtimeState._pendingChannelChoice as PendingChannelChoice | null) ?? null;
  },
  set _pendingChannelChoice(v: PendingChannelChoice | null | undefined) {
    runtimeState._pendingChannelChoice = v ?? null;
  },
};

export function setDraftChannelChoice(
  host: DraftChannelChoiceHost,
  chatKey: string | null | undefined,
  choice: PendingChannelChoice,
): void {
  host._pendingChannelChoice = choice;
  if (!chatKey) return;
  const choices = { ...host.__pendingChannelChoices };
  if (choice.channel) choices[chatKey] = choice;
  else delete choices[chatKey];
  host.__pendingChannelChoices = choices;
  persistChoices(choices);
}

export function switchDraftChannelChoice(
  host: DraftChannelChoiceHost,
  outgoingKey: string | null | undefined,
  incomingKey: string | null | undefined,
): void {
  if (outgoingKey) {
    const choices = { ...host.__pendingChannelChoices };
    const outgoing = host._pendingChannelChoice;
    if (outgoing?.channel) choices[outgoingKey] = outgoing;
    else delete choices[outgoingKey];
    host.__pendingChannelChoices = choices;
    persistChoices(choices);
  }
  host._pendingChannelChoice = incomingKey
    ? (host.__pendingChannelChoices?.[incomingKey] ?? null)
    : null;
}

export function draftChannelChoiceFor(
  host: DraftChannelChoiceHost,
  chatKey: string | null | undefined,
): PendingChannelChoice | null {
  return chatKey ? (host.__pendingChannelChoices?.[chatKey] ?? null) : null;
}

export function dropDraftChannelChoice(
  host: DraftChannelChoiceHost,
  chatKey: string,
  clearLegacyFallback = false,
): void {
  const keyedChoice = host.__pendingChannelChoices?.[chatKey] ?? null;
  if (keyedChoice) {
    const choices = { ...host.__pendingChannelChoices };
    delete choices[chatKey];
    host.__pendingChannelChoices = choices;
    persistChoices(choices);
  }
  const globalChoiceBelongsToKey =
    keyedChoice !== null && host._pendingChannelChoice === keyedChoice;
  if (
    globalChoiceBelongsToKey
    || (clearLegacyFallback && keyedChoice === null)
  ) {
    host._pendingChannelChoice = null;
  }
}

export interface ChannelRollbackSnapshot {
  channel: string | null;
  account_id: string | null;
  peer: string | null;
  peer_display: string | null;
}

const _pendingChannelRollbacks = new Map<string, ChannelRollbackSnapshot[]>();

/** Record pre-optimistic channel state for an in-flight ``set_conversation_channel``. */
export function rememberChannelRollback(
  sessionId: string,
  prev: ChannelRollbackSnapshot,
): void {
  if (!sessionId) return;
  const queue = _pendingChannelRollbacks.get(sessionId) ?? [];
  queue.push({ ...prev });
  _pendingChannelRollbacks.set(sessionId, queue);
}

/**
 * Settle the oldest in-flight ``set_conversation_channel`` success.
 * Returns ``true`` when no newer optimistic update is still in flight
 * (so the UI may apply ``confirmed``), or ``false`` while a newer pick
 * is still pending (rebasing that next entry's rollback onto ``confirmed``).
 */
export function confirmChannelRollback(
  sessionId: string,
  confirmed: ChannelRollbackSnapshot,
): boolean {
  if (!sessionId) return true;
  const queue = _pendingChannelRollbacks.get(sessionId);
  if (!queue || queue.length === 0) return true;
  queue.shift();
  if (queue.length === 0) {
    _pendingChannelRollbacks.delete(sessionId);
    return true;
  }
  queue[0] = { ...confirmed };
  return false;
}

/** Pop the oldest pending rollback on failure, returning it once no newer request remains. */
export function consumeChannelRollback(
  sessionId: string,
): ChannelRollbackSnapshot | null {
  if (!sessionId) return null;
  const queue = _pendingChannelRollbacks.get(sessionId);
  if (!queue || queue.length === 0) return null;
  const snap = queue.shift() ?? null;
  if (queue.length === 0) {
    _pendingChannelRollbacks.delete(sessionId);
    return snap;
  }
  if (snap) queue[0] = { ...snap };
  return null;
}

/** Drain and return all oldest unconfirmed rollback snapshots (e.g. on disconnect). */
export function drainAllChannelRollbacks(): Array<[string, ChannelRollbackSnapshot]> {
  const out: Array<[string, ChannelRollbackSnapshot]> = [];
  for (const [sid, queue] of _pendingChannelRollbacks.entries()) {
    if (queue.length > 0) out.push([sid, queue[0]]);
  }
  _pendingChannelRollbacks.clear();
  return out;
}

/** Discard saved rollback snapshots once the backend confirms or evicts. */
export function clearChannelRollback(sessionId: string): void {
  if (sessionId) _pendingChannelRollbacks.delete(sessionId);
}
