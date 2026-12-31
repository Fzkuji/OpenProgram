/**
 * Ask the worker which paths name a file or folder the chat can open.
 *
 * Every reply on screen asks about its path-looking strings at once: the
 * questions of one tick are joined into one `/api/file-paths` request per
 * chat (64 paths at most each), and each answer is kept for a while, so
 * scrolling back over a reply asks nothing. A missing path is asked again
 * sooner, because the agent may still create it.
 */

export type FileFetch = (input: string, init?: RequestInit) => Promise<Response>;

export interface PathAnswer {
  path: string;
  kind: "file" | "folder";
}

const FOUND_TTL = 5 * 60_000;
const MISSING_TTL = 20_000;
const MAX_PER_REQUEST = 64;
const MAX_KEPT = 2000;

interface Answer { value: PathAnswer | null; at: number }

const answers = new Map<string, Answer>();
const waiting = new Map<string, Promise<PathAnswer | null>>();
let batch: Map<string, Map<string, (value: PathAnswer | null) => void>> | null = null;
let fetcher: FileFetch = (input, init) => fetch(input, init);

const key = (sessionId: string, path: string) => `${sessionId}\n${path}`;

function remember(sessionId: string, path: string, value: PathAnswer | null, now: number) {
  if (answers.size >= MAX_KEPT) answers.delete(answers.keys().next().value!);
  answers.set(key(sessionId, path), { value, at: now });
}

/** The answer already known for a path, or undefined when it must be asked. */
export function knownPathTarget(sessionId: string, path: string, now = Date.now()): PathAnswer | null | undefined {
  const hit = answers.get(key(sessionId, path));
  if (!hit) return undefined;
  if (now - hit.at > (hit.value ? FOUND_TTL : MISSING_TTL)) return undefined;
  return hit.value;
}

/** The confirmed file path already known for `path`, or null/undefined. */
export function knownFilePath(sessionId: string, path: string, now = Date.now()): string | null | undefined {
  const hit = knownPathTarget(sessionId, path, now);
  if (hit === undefined) return undefined;
  return hit?.kind === "file" ? hit.path : null;
}

async function send(sessionId: string, paths: Map<string, (value: PathAnswer | null) => void>) {
  const list = [...paths.keys()];
  for (let start = 0; start < list.length; start += MAX_PER_REQUEST) {
    const chunk = list.slice(start, start + MAX_PER_REQUEST);
    const params = new URLSearchParams();
    for (const path of chunk) params.append("path", path);
    if (sessionId) params.set("session_id", sessionId);
    let files: Record<string, string | null> = {};
    let folders: Record<string, string | null> = {};
    try {
      const response = await fetcher(`/api/file-paths?${params}`, { cache: "no-store" });
      if (response.ok) {
        const body = (await response.json()) as {
          files?: Record<string, string | null>;
          folders?: Record<string, string | null>;
        };
        files = body.files ?? {};
        folders = body.folders ?? {};
      }
    } catch { /* Unreachable worker: every path stays plain text. */ }
    const now = Date.now();
    for (const path of chunk) {
      const file = typeof files[path] === "string" ? files[path] : null;
      const folder = !file && typeof folders[path] === "string" ? folders[path] : null;
      const value: PathAnswer | null = file
        ? { path: file, kind: "file" }
        : folder
          ? { path: folder, kind: "folder" }
          : null;
      remember(sessionId, path, value, now);
      waiting.delete(key(sessionId, path));
      paths.get(path)!(value);
    }
  }
}

/** The absolute file or folder each path names, or null. Never rejects. */
export function lookupPathTargets(sessionId: string, paths: string[]): Promise<Map<string, PathAnswer | null>> {
  const result = new Map<string, PathAnswer | null>();
  const pending: Promise<void>[] = [];
  for (const path of new Set(paths)) {
    const known = knownPathTarget(sessionId, path);
    if (known !== undefined) { result.set(path, known); continue; }
    let promise = waiting.get(key(sessionId, path));
    if (!promise) {
      if (!batch) {
        batch = new Map();
        setTimeout(() => {
          const due = batch!;
          batch = null;
          for (const [session, items] of due) void send(session, items);
        }, 0);
      }
      const items = batch.get(sessionId) ?? new Map<string, (value: PathAnswer | null) => void>();
      batch.set(sessionId, items);
      promise = new Promise<PathAnswer | null>(resolve => items.set(path, resolve));
      waiting.set(key(sessionId, path), promise);
    }
    pending.push(promise.then(value => { result.set(path, value); }));
  }
  return Promise.all(pending).then(() => result);
}

/** The absolute file each path names, or null. Never rejects. */
export async function lookupFilePaths(sessionId: string, paths: string[]): Promise<Map<string, string | null>> {
  const targets = await lookupPathTargets(sessionId, paths);
  const result = new Map<string, string | null>();
  for (const [path, answer] of targets) {
    result.set(path, answer?.kind === "file" ? answer.path : null);
  }
  return result;
}

/** Tests replace the network and start from an empty memory. */
export function resetFilePathLookup(fetch?: FileFetch) {
  answers.clear();
  waiting.clear();
  batch = null;
  fetcher = fetch ?? ((input, init) => globalThis.fetch(input, init));
}
