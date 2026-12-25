/**
 * Telegram-style local snapshot cache for the session list and project
 * registry across Desktop, Web, and Mobile.
 *
 * Shows the last known active sessions + project groups the moment the
 * app opens (before the WebSocket responds), then replaces or patches them
 * when live server data arrives. Strictly caps cached sessions to
 * unarchived rows (max MAX_CACHED_SESSIONS) and keeps only slim sidebar
 * summary fields so neither localStorage nor IndexedDB bloat with heavy
 * transcript/graph payloads or stale "Running" markers.
 *
 * Desktop and Web write the session list asynchronously to IndexedDB so
 * startup stays off the main-thread localStorage path; the Mobile container
 * keeps synchronous localStorage per computer name (and keeps project groups).
 */

import { mobileBridge } from "@/lib/mobile/bridge";
import { readLocal, writeLocal } from "@/lib/storage/local-storage";

const MOBILE_PREFIX = "openprogram.mobile.sessions:";
const WEB_PREFIX = "openprogram.web.sessions:";
const MOBILE_PROJECTS = "openprogram.mobile.projects:";
const DELAY_MS = 1500;
export const MAX_CACHED_SESSIONS = 200;

const CACHE_DB = "openprogram-session-cache";
const CACHE_STORE = "snapshots";

let pending: ReturnType<typeof setTimeout> | undefined;
let dbPromise: Promise<IDBDatabase | null> | null = null;

function openCacheDb(): Promise<IDBDatabase | null> {
  if (typeof indexedDB === "undefined") return Promise.resolve(null);
  if (!dbPromise) {
    dbPromise = new Promise((resolve) => {
      try {
        const request = indexedDB.open(CACHE_DB, 1);
        request.onupgradeneeded = () => {
          if (!request.result.objectStoreNames.contains(CACHE_STORE)) {
            request.result.createObjectStore(CACHE_STORE);
          }
        };
        request.onsuccess = () => resolve(request.result);
        request.onerror = () => resolve(null);
      } catch {
        resolve(null);
      }
    });
  }
  return dbPromise;
}

async function writeIdbSnapshot(key: string, rows: readonly object[]): Promise<void> {
  const handle = await openCacheDb();
  if (!handle) return;
  try {
    const store = handle.transaction(CACHE_STORE, "readwrite").objectStore(CACHE_STORE);
    store.put(rows, key);
  } catch {
    /* storage unavailable or quota exceeded: next start waits for live list */
  }
}

async function readIdbSnapshot<T>(key: string): Promise<T[] | null> {
  const handle = await openCacheDb();
  if (!handle) return null;
  try {
    const store = handle.transaction(CACHE_STORE, "readonly").objectStore(CACHE_STORE);
    const rows = await new Promise<unknown>((resolve) => {
      const request = store.get(key);
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => resolve(null);
    });
    return Array.isArray(rows) && rows.length ? (rows as T[]) : null;
  } catch {
    return null;
  }
}

function shouldUseLocalStorageSnapshot(): boolean {
  return !!mobileBridge() || typeof indexedDB === "undefined";
}

function scopeSuffix(): string | null {
  const mobile = mobileBridge();
  if (mobile) return mobile.computer.name;
  if (typeof window === "undefined") return null;
  return window.location?.origin || "local";
}

function sessionKey(): string | null {
  const mobile = mobileBridge();
  if (mobile) return MOBILE_PREFIX + mobile.computer.name;
  const suffix = scopeSuffix();
  return suffix ? WEB_PREFIX + suffix : null;
}

function projectsKey(): string | null {
  const mobile = mobileBridge();
  return mobile ? MOBILE_PROJECTS + mobile.computer.name : null;
}

type CacheableRow = {
  id?: string;
  title?: unknown;
  created_at?: number;
  updated_at?: number;
  agent_id?: unknown;
  source?: unknown;
  origin?: unknown;
  machine_id?: unknown;
  status?: unknown;
  peer_display?: unknown;
  channel?: unknown;
  harness?: unknown;
  model?: unknown;
  account_id?: unknown;
  peer?: unknown;
  preview?: unknown;
  pinned?: unknown;
  archived?: boolean;
  group?: unknown;
  unread?: unknown;
  project?: unknown;
  project_id?: unknown;
  sort_at?: unknown;
  sort_since?: unknown;
  [k: string]: unknown;
};

function toCacheSummary(row: CacheableRow): Record<string, unknown> {
  const out: Record<string, unknown> = { id: row.id };
  if (row.title !== undefined) out.title = row.title;
  if (row.created_at !== undefined) out.created_at = row.created_at;
  if (row.updated_at !== undefined) out.updated_at = row.updated_at;
  if (row.agent_id !== undefined) out.agent_id = row.agent_id;
  if (row.source !== undefined) out.source = row.source;
  if (row.origin !== undefined) out.origin = row.origin;
  if (row.machine_id !== undefined) out.machine_id = row.machine_id;
  // Persist durable lifecycle statuses (`needs_input`, `done`, `failed`, `idle`)
  // so cold-cache-to-live startup never flickers status dots, while omitting
  // transient `"running"` markers that may have settled while the app was closed.
  if (row.status !== undefined && row.status !== "running") out.status = row.status;
  if (row.peer_display !== undefined) out.peer_display = row.peer_display;
  if (row.channel !== undefined) out.channel = row.channel;
  if (row.harness !== undefined) out.harness = row.harness;
  if (row.model !== undefined) out.model = row.model;
  if (row.account_id !== undefined) out.account_id = row.account_id;
  if (row.peer !== undefined) out.peer = row.peer;
  if (row.preview !== undefined) out.preview = row.preview;
  if (row.pinned !== undefined) out.pinned = row.pinned;
  if (row.archived !== undefined) out.archived = row.archived;
  if (row.group !== undefined) out.group = row.group;
  if (row.unread !== undefined) out.unread = row.unread;
  if (row.project !== undefined) out.project = row.project;
  if (row.project_id !== undefined) out.project_id = row.project_id;
  if (row.sort_at !== undefined) out.sort_at = row.sort_at;
  if (row.sort_since !== undefined) out.sort_since = row.sort_since;
  return out;
}

/** Keep the list just seen (debounced): the first MAX_CACHED_SESSIONS of
 *  `recent`, the active conversations newest first, read when it is written. */
export function cacheSessionList(recent: () => readonly object[]): void {
  const at = sessionKey();
  if (!at) return;
  clearTimeout(pending);
  pending = setTimeout(() => {
    const kept = (recent() as readonly CacheableRow[]).slice(0, MAX_CACHED_SESSIONS).map(toCacheSummary);
    if (shouldUseLocalStorageSnapshot()) {
      writeLocal(at, JSON.stringify(kept));
    } else {
      void writeIdbSnapshot(at, kept);
    }
  }, DELAY_MS);
}

/** The synchronous list kept from the last run (Mobile / non-IDB environments), or null. */
export function cachedSessionList<T>(): T[] | null {
  if (!shouldUseLocalStorageSnapshot()) return null;
  const at = sessionKey();
  if (!at) return null;
  try {
    const raw = readLocal(at);
    const rows = raw ? (JSON.parse(raw) as unknown) : null;
    return Array.isArray(rows) && rows.length ? (rows as T[]) : null;
  } catch {
    return null;
  }
}

/** Restore the cached session list from synchronous storage or IndexedDB. */
export async function restoreCachedSessionList<T>(): Promise<T[] | null> {
  const sync = cachedSessionList<T>();
  if (sync) return sync;
  if (typeof indexedDB === "undefined") return null;
  const at = sessionKey();
  if (!at) return null;
  return readIdbSnapshot<T>(at);
}

/** Keep the project registry the computer just sent (Mobile app only). */
export function cacheProjects(projects: readonly object[]): void {
  const at = projectsKey();
  if (!at) return;
  writeLocal(at, JSON.stringify(projects));
}

/** The project registry kept from the last run (Mobile app only), or null. */
export function cachedProjects<T>(): T[] | null {
  const at = projectsKey();
  if (!at) return null;
  try {
    const raw = readLocal(at);
    const rows = raw ? (JSON.parse(raw) as unknown) : null;
    return Array.isArray(rows) && rows.length ? (rows as T[]) : null;
  } catch {
    return null;
  }
}
