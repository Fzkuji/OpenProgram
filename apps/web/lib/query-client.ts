/**
 * The app's react-query client: how long answers are kept and how failed
 * reads behave. The window has one (`getQueryClient`); it follows the
 * Worker's change frames (`followQueryTopics`) from the start, and
 * `app/providers.tsx` hands it to the components.
 *
 * It holds every answer of the Worker the page keeps outside a transcript:
 * the queries of the components, the Settings reads
 * (`lib/prefs/settings-cache.ts`) and the reads of the pages
 * (`lib/abilities/kept-read.ts`).
 *
 * An answer is fresh until something says it changed: a change this window
 * made invalidates its keys, a Worker topic below invalidates the keys read
 * from it, and a reconnect (or a first connection whose missed changes the
 * Worker cannot name) invalidates everything. Its age does not matter.
 * A viewer of an invalidated answer sees it at once while it is read again.
 */
import { QueryCache, QueryClient, type Query, type QueryKey } from "@tanstack/react-query";
import { onChanged, onMissedEverything } from "./net/ws/change-bus.ts";

/** The first part of a Settings read's key; the second names the topic it
 *  follows beside `settings`, the third is its address. */
export const SETTINGS_READ = "settings-read";

/** The first part of the key of a read `lib/abilities/kept-read.ts` keeps. */
export const KEPT_READ = "kept-read";

const CHAT_FOLDER: QueryKey = ["chat-folder"];

/** What this window tells itself when a chat's folder may hold other files. */
const FOLDER_EVENTS = ["project-changed", "op:git-changed"] as const;

/** Which cached answers each Worker topic makes old, by key prefix. */
export const QUERY_TOPICS: Readonly<Record<string, readonly QueryKey[]>> = {
  // config.json: enabled models, providers, Agents' defaults.
  settings: [["models-enabled"], ["provider-fallback"], ["agents"], [SETTINGS_READ]],
  // A credential changed or a provider call was recorded: quotas, keys and
  // what a refused call could fall back to.
  routing: [["models-enabled", "provider-status"], ["provider-credentials"], ["session-credentials"], ["provider-fallback"], [SETTINGS_READ, "routing"]],
  channels: [[SETTINGS_READ, "channels"]],
  agents: [["agents"]],
  applications: [["applications"]],
  // Reports waiting for the user (lib/agents/pending-inbox.ts).
  inbox: [["always-on-pending"], ["project-board"]],
  // What a chat's folder and conversation bring (lib/projects/chat-folder.ts).
  project_commands: [CHAT_FOLDER],
  folder_trust: [CHAT_FOLDER],
  web_preview: [CHAT_FOLDER],
  hidden_secrets: [CHAT_FOLDER],
  // A task of a project's board (lib/projects/project-board.ts); a question of its agent comes with `inbox`.
  project_board: [["project-board"]],
};

/** Topics whose frames name conversations: the answers under `[query, id]`
 *  become old, and what shows that conversation asks again. */
const CONVERSATION_TOPICS: Readonly<Record<string, string>> = {
  "conversation.resources": "session-resources",
  "system_access.waits": "system-access-waits",
};

/** Queries whose answer was being read when it changed: that answer is old
 *  as it arrives. The library would take it for the new state. */
const changedMeanwhile = new WeakSet<Query>();

/** Make the answers `matches` names old: those on screen are read again
 *  (`read`), any other when it is next asked for. */
export function makeOld(client: QueryClient, matches: (query: Query) => boolean, read: "active" | "none" = "active"): void {
  for (const query of client.getQueryCache().findAll({ fetchStatus: "fetching", predicate: matches })) {
    // One on screen that has an answer is cancelled and sent again below.
    if (read === "none" || !query.isActive() || query.state.data === undefined) changedMeanwhile.add(query);
  }
  void client.invalidateQueries({ predicate: matches, refetchType: read });
}

/** Whether the kept answer still says what the Worker would. */
export function answerIsCurrent(queryKey: QueryKey): boolean {
  const state = getQueryClient().getQueryState(queryKey);
  return state?.status === "success" && !state.isInvalidated;
}

/** A hidden window reads its Settings and its chat's folder again once it shows. */
const waitsToShow = (query: Query) => (query.queryKey[0] === SETTINGS_READ || query.queryKey[0] === CHAT_FOLDER[0])
  && typeof document !== "undefined" && document.visibilityState === "hidden";

function hasPrefix(queryKey: QueryKey, prefix: QueryKey): boolean {
  return prefix.length <= queryKey.length
    && prefix.every((part, index) => JSON.stringify(part) === JSON.stringify(queryKey[index]));
}

/** Invalidate cached answers when their topic changes or the socket comes
 *  back. Returns the stop.
 *
 *  The notices of one moment are applied together, so each query is read
 *  once however many of them name it: the socket coming back tells every
 *  topic and then everything, and an invalidation while a read is out
 *  cancels that read and sends another. */
export function followQueryTopics(client: QueryClient): () => void {
  let due: QueryKey[] | "all" | null = null;
  const flush = () => {
    const keys = due;
    due = null;
    if (!keys) return;
    const named = (query: Query) => keys === "all" || keys.some((key) => hasPrefix(query.queryKey, key));
    makeOld(client, (query) => named(query) && waitsToShow(query), "none");
    makeOld(client, (query) => named(query) && !waitsToShow(query));
  };
  const onShown = () => {
    if (document.visibilityState === "hidden") return;
    for (const queryKey of [[SETTINGS_READ], CHAT_FOLDER]) {
      void client.refetchQueries({ queryKey, type: "active", predicate: (query) => query.state.isInvalidated });
    }
  };
  const invalidate = (keys: readonly QueryKey[] | "all") => {
    if (due === null) queueMicrotask(flush);
    if (keys === "all") due = "all";
    else if (due !== "all") due = [...(due ?? []), ...keys];
  };
  const offs = Object.entries(QUERY_TOPICS).map(([topic, keys]) => onChanged(topic, () => invalidate(keys)));
  // At once: who shows the conversation reads as it hears the same notice.
  for (const [topic, name] of Object.entries(CONVERSATION_TOPICS)) {
    offs.push(onChanged(topic, (ids) => makeOld(client, ({ queryKey }) => queryKey[0] === name
      && (ids === null || ids.includes(String(queryKey[1]))), "none")));
  }
  offs.push(onMissedEverything(() => invalidate("all")));
  if (typeof document !== "undefined") {
    document.addEventListener("visibilitychange", onShown);
    offs.push(() => document.removeEventListener("visibilitychange", onShown));
  }
  if (typeof window !== "undefined") {
    const onFolder = () => invalidate([CHAT_FOLDER]);
    for (const name of FOLDER_EVENTS) window.addEventListener(name, onFolder);
    offs.push(() => { for (const name of FOLDER_EVENTS) window.removeEventListener(name, onFolder); });
  }
  return () => { for (const off of offs) off(); };
}

/** Answers stay this long after their last viewer unmounts, so going back
 *  to a page shows its data at once instead of reading it from nothing (the
 *  library's 5 minutes dropped it between ordinary visits). */
export const QUERY_KEEP_MS = 30 * 60_000;

/** A request the worker answered with 4xx: asking again gets the same. */
function isClientError(error: unknown): boolean {
  const status = (error as { status?: unknown } | null)?.status;
  return typeof status === "number" && status >= 400 && status < 500;
}

export function createAppQueryClient(): QueryClient {
  const client: QueryClient = new QueryClient({
    queryCache: new QueryCache({
      onSettled: (_data, _error, query) => {
        if (changedMeanwhile.delete(query as Query)) void client.invalidateQueries({ queryKey: query.queryKey, exact: true });
      },
      // A failed background read keeps its last data and tries again on
      // its own; it is logged, never shown.
      onError: (error, query) => console.warn("[query] read failed", query.queryKey, error),
    }),
    defaultOptions: {
      queries: {
        staleTime: Infinity,
        gcTime: QUERY_KEEP_MS,
        refetchOnWindowFocus: false,
        // Quiet retries with the library's backoff (1 s doubling to 30 s)
        // for as long as the worker cannot answer; a 4xx answer is final.
        retry: (_failures, error) => !isClientError(error),
      },
    },
  });
  // Settings answers and the reads of the pages stay for the whole visit, and
  // are asked for without a network too: the Worker is mostly on this computer.
  for (const read of [SETTINGS_READ, KEPT_READ, ...Object.values(CONVERSATION_TOPICS)]) {
    client.setQueryDefaults([read], { gcTime: Infinity, networkMode: "always" });
  }
  return client;
}

let client: QueryClient | null = null;

/** The window's one client. */
export function getQueryClient(): QueryClient {
  if (!client) {
    client = createAppQueryClient();
    followQueryTopics(client);
  }
  return client;
}
