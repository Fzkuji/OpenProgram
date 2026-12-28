import { wsRequest } from "@/lib/net/ws/ws-request";

/**
 * One project list per conversation. Its current_project_id is specific
 * to that conversation. Drafts and the sidebar use the empty key.
 *
 * Readers share an in-flight request and reuse a successful answer. An
 * invalidation cancels the request and requires another read. A pane that
 * is still open can keep showing the last good snapshot during that read,
 * even if it fails. All panes see the same snapshot when any reader retries.
 */
interface Entry {
  pending?: { promise: Promise<unknown>; controller: AbortController };
  value?: unknown;
  fresh: boolean;
  listeners: Set<() => void>;
  freshListeners: Set<() => void>;
}

/** What the page reads of a project. A chat's row names its project, and the
 *  counts come with the list of chats, so neither is asked for here. */
const PROJECT_FIELDS = ["name", "path", "is_default", "machine_id", "machine_name", "path_missing", "path_replaced", "location_state",
  "location_revision", "status", "hidden", "icon", "logo_url", "logo_version", "description", "source_folders", "updated_at"];

const answers = new Map<string, Entry>();

function entryFor(key: string): Entry {
  const found = answers.get(key);
  if (found) return found;
  const entry: Entry = { fresh: false, listeners: new Set(), freshListeners: new Set() };
  answers.set(key, entry);
  return entry;
}

function releaseStale(key: string, entry: Entry): void {
  if (entry.fresh || entry.listeners.size) return;
  // A file reader needs notifications, but cannot keep a stale folder
  // binding alive for a pane that opens after the original pane left.
  delete entry.value;
  if (!entry.pending && !entry.freshListeners.size && answers.get(key) === entry) answers.delete(key);
}

export function forgetProjectLists(): void {
  for (const [key, entry] of answers) {
    const previous = entry.pending;
    delete entry.pending;
    const wasFresh = entry.fresh;
    entry.fresh = false;
    releaseStale(key, entry);
    previous?.controller.abort();
    if (wasFresh) for (const notify of entry.freshListeners) notify();
    // A registry refresh can invalidate a pane without a project-changed
    // event. Let direct readers start first, then cover only live panes
    // that still need a fresh answer on this connection.
    if (entry.freshListeners.size) queueMicrotask(() => {
      if (disconnected || !entry.freshListeners.size || answers.get(key) !== entry) return;
      if (!entry.fresh && !entry.pending) void listSessionProjects(key);
    });
  }
}

export function subscribeSessionProjects(
  sessionId: string | null | undefined,
  notify: () => void,
  mode: "latest" | "fresh" = "latest",
): () => void {
  const key = sessionId || "";
  const entry = entryFor(key);
  const listeners = mode === "fresh" ? entry.freshListeners : entry.listeners;
  listeners.add(notify);
  return () => {
    listeners.delete(notify);
    releaseStale(key, entry);
  };
}

/** Stable snapshot for currently bound panes. A refresh uses listSessionProjects. */
export function peekSessionProjects<T extends { session_id?: string | null }>(
  sessionId: string | null | undefined,
  mode: "latest" | "fresh" = "latest",
): T | null {
  const entry = answers.get(sessionId || "");
  if (mode === "fresh" && !entry?.fresh) return null;
  return (entry?.value as T | undefined) ?? null;
}

let disconnected = false;

function onBrowserConnection(event: Event): void {
  forgetProjectLists();
  const connected = (event as CustomEvent<{ connected?: boolean }>).detail?.connected;
  if (connected === false) {
    disconnected = true;
  } else if (connected === true && disconnected) {
    disconnected = false;
    window.dispatchEvent(new Event("project-changed"));
  }
}

if (typeof window !== "undefined") {
  // Registered when the module loads, so it runs before any reader's own
  // `project-changed` listener asks again.
  window.addEventListener("project-changed", forgetProjectLists);
  window.addEventListener("op:browser-connection", onBrowserConnection);
}

/** The projects as a conversation's list has them, or is about to; it names
 *  that conversation's own project besides, which the plain list does not. */
async function plainList<T extends { session_id?: string | null }>(): Promise<T | null> {
  const [of, entry] = [...answers].find(([key, one]) => key && (one.fresh || one.pending)) ?? [];
  const list = entry && await listSessionProjects<T & { projects?: unknown }>(of).catch(() => null);
  if (!list || !Array.isArray(list.projects)) return null;
  return { ...list, session_id: null, current_project_id: null };
}

export function listSessionProjects<T extends { session_id?: string | null }>(
  sessionId: string | null | undefined,
): Promise<T | null> {
  const key = sessionId || "";
  const entry = entryFor(key);
  if (entry.fresh) return Promise.resolve(entry.value as T);
  if (entry.pending) return entry.pending.promise as Promise<T | null>;

  // Same-session reads across a change have identical session_id. Only
  // the direct response to this request may replace the snapshot.
  const controller = new AbortController();
  const ask = () => wsRequest<T>(
    "list_projects",
    { session_id: key, fields: PROJECT_FIELDS },
    "projects_list",
    (data) => (data.session_id || "") === key,
    undefined,
    { requestId: true, signal: controller.signal },
  );
  // A page opening asks for both lists in one moment: the plain one then
  // takes the projects of the conversation's.
  const answer = key ? ask() : Promise.resolve().then(() => plainList<T>()).then((found) => found ?? ask());
  const promise = answer.then((reply) => {
    if (entry.pending?.controller !== controller) return null;
    delete entry.pending;
    if (!reply) {
      releaseStale(key, entry);
      return null;
    }
    // Coordination metadata belongs to this read, not to the project list.
    const data: T & { request_id?: string; action?: string; projects?: unknown; status?: unknown } = { ...reply };
    delete data.request_id;
    delete data.action;
    if (data.status === "error" || !Array.isArray(data.projects)) {
      releaseStale(key, entry);
      return data;
    }
    entry.fresh = true;
    if (!entry.value || JSON.stringify(entry.value) !== JSON.stringify(data)) {
      entry.value = data;
      for (const notify of entry.listeners) notify();
    }
    // File readers temporarily lose their valid selection on invalidation.
    // Even an unchanged answer makes it available again.
    for (const notify of entry.freshListeners) notify();
    return entry.value as T;
  }, (error) => {
    if (entry.pending?.controller !== controller) return null;
    delete entry.pending;
    releaseStale(key, entry);
    throw error;
  });
  entry.pending = { promise, controller };
  return promise;
}
