"use client";

/**
 * What Activity last read of each conversation, kept for the life of the page.
 *
 * Activity reads four things of a conversation: its open executions, its
 * programs and calls, the helpers' roster and its own work; its pages add a
 * branch's or a task's runs, an open program and an open run's record.
 * Opening the tab, a page, or coming back to a conversation draws the last
 * read at once and reads again behind it, so a refresh replaces rows in
 * place instead of starting from an empty, folded list. A read that fails
 * leaves the last one on screen.
 *
 * A read is fresh while no execution or Job of its conversation has moved
 * since it was taken, the Worker has not said its runs, roster, work or
 * processes changed, and the socket that reports those moves has stayed open;
 * its age does not matter. Coming back to a fresh read does not read again.
 *
 * A move names the conversations that show the run, so the others read
 * nothing (`onRunMoves`). Most moves are a step: the run saved a point and
 * goes on in the state its conversation's list already shows.
 */
import { useSessionStore } from "@/lib/session-store";
import { sameData } from "@/lib/session-store/same-data";
import { onChanged } from "@/lib/net/ws/changes";
import type { ExecutionUpdateDetail, JobStatusDetail } from "@/lib/net/ws/ws-events";
import type { ExecutionSnapshot } from "./execution-debugger";

export type ActivityReadKind = "executions" | "processes" | "program" | "roster" | "work" | "runs" | "task-runs" | "inspection";

/** Reads kept; the least recently read go first. */
const KEPT = 256;
/** Programs among them: each holds up to 2 MiB of output. */
const KEPT_PROGRAMS = 8;

const reads = new Map<string, { value: unknown; at: number; moves: number }>();
/** How many times something named no conversation, or the socket changed state. */
let moves = 0;
/** How many times each conversation was named. */
const movesOf = new Map<string, number>();
const changed = (sessions: readonly string[] | null) => {
  if (!sessions) moves += 1;
  else for (const session of sessions) movesOf.set(session, (movesOf.get(session) ?? 0) + 1);
};
const movesUntilNow = (key: string) => moves + (movesOf.get(key.split("\u0000", 1)[0]) ?? 0);

type RunMoveEvent = CustomEvent<(ExecutionUpdateDetail & JobStatusDetail) | null>;
/** The conversations that show the run that moved; null when the frame names none. */
const conversationsOf = (event: Event): readonly string[] | null => (event as RunMoveEvent).detail?.conversations ?? null;
const moved = (event: Event) => changed(conversationsOf(event));

if (typeof window !== "undefined") {
  window.addEventListener("op:execution-update", moved);
  window.addEventListener("op:job-status", moved);
  // The Worker's change notices for what Activity reads (runs, topics, the
  // roster, tasks, programs and calls).
  for (const topic of ["runs", "roster", "work", "processes"]) onChanged(topic, changed);
  useSessionStore.subscribe((state, previous) => {
    if (state.wsStatus !== previous.wsStatus) changed(null);
  });
}

const keyOf = (kind: ActivityReadKind, sessionId: string) => `${kind}\u0000${sessionId}`;

/** The key of one thing read inside a conversation (a branch's runs, a
 *  program), for the `sessionId` argument of the functions below. */
export const activityReadKey = (sessionId: string, ...parts: (string | null | undefined)[]): string =>
  [sessionId, ...parts.map(part => part ?? "")].join("\u0000");

/** Where a read starts: pass it back to `rememberActivityRead` with the
 *  answer, since a move while the request is out may be missing from it. */
export function activityReadStart(sessionId: string): { at: number; moves: number } {
  return { at: Date.now(), moves: movesUntilNow(sessionId) };
}

/** Keep what was just read of a conversation. */
export function rememberActivityRead<T>(kind: ActivityReadKind, sessionId: string, value: T, start: { at: number; moves: number }): void {
  const key = keyOf(kind, sessionId);
  reads.delete(key);
  reads.set(key, { value, ...start });
  while (reads.size > KEPT) reads.delete(reads.keys().next().value as string);
  if (kind !== "program") return;
  const programs = [...reads.keys()].filter(key => key.startsWith(keyOf("program", "")));
  for (const key of programs.slice(0, -KEPT_PROGRAMS)) reads.delete(key);
}

/** The last read of a conversation, or null when there is none. */
export function lastActivityRead<T>(kind: ActivityReadKind, sessionId: string | null): T | null {
  if (!sessionId) return null;
  const read = reads.get(keyOf(kind, sessionId));
  return read ? read.value as T : null;
}

/** True when the last read still says what the server would. */
export function activityReadIsFresh(kind: ActivityReadKind, sessionId: string): boolean {
  const read = reads.get(keyOf(kind, sessionId));
  if (!read) return false;
  return read.moves === movesUntilNow(sessionId) && useSessionStore.getState().wsStatus === "open";
}

/** The key of a conversation's open executions, as Activity lists them. */
export const openExecutionsKey = (sessionId: string): string => activityReadKey(sessionId, "open");

/** A move that leaves the run as the conversation's list shows it, one saved
 *  point further. */
export interface RunStep {
  execution: ExecutionSnapshot;
  eventSequence: number | undefined;
  /** The tool calls of the run that have not returned. */
  openCalls: readonly string[] | null;
}

function stepOf(sessionId: string, event: Event): RunStep | null {
  const detail = (event as RunMoveEvent).detail;
  const execution = detail?.execution;
  if (!execution || !detail.conversations) return null;
  const shown = lastActivityRead<{ snapshots: Record<string, ExecutionSnapshot> }>("executions", openExecutionsKey(sessionId))?.snapshots[execution.execution_id];
  if (!shown || shown.status !== execution.status || (shown.reason_code ?? null) !== (execution.reason_code ?? null)
    || (shown.current_attempt_id ?? null) !== (execution.current_attempt_id ?? null)
    || !sameData(shown.capabilities, execution.capabilities)) return null;
  return { execution, eventSequence: detail.event_sequence, openCalls: detail.open_calls ?? null };
}

/** Hear of each move of a run the conversation shows, with the step it was
 *  when it was only that. A move that names no conversation may be of any. */
export function onRunMoves(sessionId: string, listener: (step: RunStep | null) => void): () => void {
  const heard = (event: Event) => {
    const conversations = conversationsOf(event);
    if (!conversations || conversations.includes(sessionId)) listener(stepOf(sessionId, event));
  };
  window.addEventListener("op:execution-update", heard);
  window.addEventListener("op:job-status", heard);
  return () => {
    window.removeEventListener("op:execution-update", heard);
    window.removeEventListener("op:job-status", heard);
  };
}

/** Forget every read (tests). */
export function forgetActivityReads(): void {
  reads.clear();
}
