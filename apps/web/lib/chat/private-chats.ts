/**
 * Which conversations are private: their text is not kept in this browser,
 * no list shows them, and closing the chat deletes them (private-chat-end.ts).
 *
 * Only the ids are stored, so that a reload knows them before the server
 * answers. A window learns of one it did not start from the conversation's
 * summary (`private`).
 */
import { readLocal, removeLocal, writeLocal } from "../storage/local-storage.ts";

const KEY = "openprogram.private-chats";
const listeners = new Set<() => void>();
let held: ReadonlySet<string> | null = null;
let followsStorage = false;

function read(): Set<string> {
  try {
    const ids: unknown = JSON.parse(readLocal(KEY) ?? "[]");
    return new Set(Array.isArray(ids) ? ids.filter((id): id is string => typeof id === "string") : []);
  } catch {
    return new Set();
  }
}

function followStorage(): void {
  if (followsStorage || typeof window === "undefined" || typeof window.addEventListener !== "function") return;
  followsStorage = true;
  window.addEventListener("storage", (event) => {
    if (event.key !== KEY) return;
    held = null;
    for (const listener of listeners) listener();
  });
}

/** The ids of the private chats, the same set until one changes. */
export function privateChats(): ReadonlySet<string> {
  followStorage();
  return held ??= read();
}

export function isPrivateChat(sessionId: string | null | undefined): boolean {
  return !!sessionId && privateChats().has(sessionId);
}

export function setPrivateChat(sessionId: string, on: boolean): void {
  if (!sessionId || isPrivateChat(sessionId) === on) return;
  // Another window may have written since this one read.
  const ids = read();
  if (on) ids.add(sessionId);
  else ids.delete(sessionId);
  held = ids;
  if (ids.size) writeLocal(KEY, JSON.stringify([...ids]));
  else removeLocal(KEY);
  for (const listener of listeners) listener();
}

export function subscribePrivateChats(listener: () => void): () => void {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

/** `entries` without those of private chats: what may be stored of a map by conversation. */
export function withoutPrivateChats<T>(entries: Record<string, T>): Record<string, T> {
  const ids = privateChats();
  if (!ids.size || !Object.keys(entries).some((id) => ids.has(id))) return entries;
  return Object.fromEntries(Object.entries(entries).filter(([id]) => !ids.has(id)));
}
