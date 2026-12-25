/** Follows a document from the moment the user asked a conversation to change it: what it was then, and whether
 *  what the window shows now came from the disk. The window can be closed and opened again in between. */
import { useEffect, useRef, useSyncExternalStore } from "react";
import type { DocumentSnapshot } from "./document-types";

export interface AskedChange {
  /** The document before the change; Undo writes it back. */
  before: DocumentSnapshot;
  /** The revision the change left on disk, once the window has read it. */
  after?: string;
}

/** What is known after the window's document went to `now`. `own` is a save of the user's own edits. */
export function follow(asked: AskedChange | null, now: DocumentSnapshot, own: boolean): AskedChange | null {
  if (!asked || now.revision === (asked.after ?? asked.before.revision)) return asked;
  // The user's edits on top of the change: writing the earlier bytes back would take them away too.
  if (own) return asked.after ? null : { before: now };
  // Changed and changed back.
  return now.revision === asked.before.revision ? { before: asked.before } : { before: asked.before, after: now.revision };
}

/** The earlier bytes stay in memory, so only the documents asked about last are followed. */
const MOST = 8;
const kept = new Map<string, AskedChange>();
const listeners = new Set<() => void>();

export function setAskedChange(key: string, asked: AskedChange | null): void {
  if (kept.get(key) === asked || (!asked && !kept.has(key))) return;
  kept.delete(key);
  if (asked) kept.set(key, asked);
  for (const old of kept.keys()) { if (kept.size <= MOST) break; kept.delete(old); }
  for (const listener of listeners) listener();
}

const subscribe = (listener: () => void) => { listeners.add(listener); return () => { listeners.delete(listener); }; };

/** The change asked for in the document `key`, kept up with the snapshots its window shows. */
export function useAskedChange(key: string, snapshot: DocumentSnapshot | null, editing: boolean): AskedChange | null {
  const asked = useSyncExternalStore(subscribe, () => kept.get(key) ?? null, () => null);
  // A save of the user's own edits comes with the state "saving" before it.
  const own = useRef<string | null>(null);
  useEffect(() => {
    if (editing) { own.current = key; return; }
    if (!snapshot) return;
    setAskedChange(key, follow(kept.get(key) ?? null, snapshot, own.current === key));
    own.current = null;
  }, [key, snapshot, editing]);
  return asked;
}
