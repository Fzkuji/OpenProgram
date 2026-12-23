/**
 * What running tool calls say of themselves (`tool_progress` frames: an MCP
 * server's progress), for the calls' rows. It is not part of the
 * conversation: the row stops reading them when the call has its result, and
 * after a reload they are back with the next frame.
 */
import { useSyncExternalStore } from "react";

/** Calls remembered. The end of a call sends no frame here, so the oldest go. */
const KEPT = 64;

const said = new Map<string, string>();
const listeners = new Set<() => void>();
const keyOf = (sessionId: string | undefined, callId: string) => `${sessionId ?? ""}\u0000${callId}`;
const tell = () => { for (const listener of listeners) listener(); };

export function noteToolProgress(sessionId: string | undefined, callId: string, text: string): void {
  const key = keyOf(sessionId, callId);
  said.delete(key);
  said.set(key, text);
  if (said.size > KEPT) said.delete(said.keys().next().value as string);
  tell();
}

const subscribe = (listener: () => void) => {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
};

const never = () => () => {};

/** The latest words of a running call, or undefined. */
export function useToolProgress(sessionId: string | undefined, callId: string | undefined, running: boolean): string | undefined {
  const read = () => (running && callId ? said.get(keyOf(sessionId, callId)) : undefined);
  // Only a running row listens: a transcript holds thousands that are done.
  return useSyncExternalStore(running && callId ? subscribe : never, read, () => undefined);
}
