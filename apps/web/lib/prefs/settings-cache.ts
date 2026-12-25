/**
 * The last answer of every Settings read, kept for the whole visit in the
 * app's query client (lib/query-client.ts).
 *
 * A Settings page shows what it read last time the moment it mounts. The
 * answer stays fresh until the Worker says what it was read from changed
 * (`changed` frames, `QUERY_TOPICS`: `settings` for config.json, `routing`
 * for providers, credentials and usage, `channels` for channel accounts) or
 * the socket reconnects; then a page showing it reads again at once, keeping
 * the old answer on screen, and any other reads it the next time it is asked
 * for. Its age does not matter. Settings opening reads every page ahead
 * (`prefetchSettings`), so even a first visit usually finds its answer here.
 *
 * - Two callers asking at the same moment share one request.
 * - A read that fails keeps the last answer, is logged, and is tried again
 *   quietly (1 s, 2 s, 4 s … up to 30 s) while a page still shows it.
 *   A page that has no answer yet can say why (`useSettingsFailure`).
 * - A change (toggle a provider, add a channel, save a key) calls
 *   `invalidate(url)` or `refreshSettings(url)`: the next read goes to the
 *   network, and the page keeps showing the old answer until the new one
 *   arrives.
 */
import { useCallback, useSyncExternalStore } from "react";
import { QueryObserver, type Query, type QueryKey } from "@tanstack/react-query";
import { answerIsCurrent, getQueryClient, makeOld, SETTINGS_READ } from "@/lib/query-client";

const RETRY_FIRST_MS = 1_000;
const RETRY_MAX_MS = 30_000;

/** Its second part is the topic beside `settings` that makes the answer old. */
function keyOf(url: string): QueryKey {
  const path = url.split("?")[0];
  const topic = path.startsWith("/api/providers") || path.startsWith("/api/usage") ? "routing"
    : path.startsWith("/api/channels") ? "channels" : "";
  return [SETTINGS_READ, topic, url];
}

/** How often in a row the read of an address has failed, and why the last time. */
const failures = new Map<string, { count: number; reason: string }>();
const failureListeners = new Set<() => void>();

/** `null` once an answer has arrived. */
function setFailure(url: string, reason: string | null): void {
  if (reason === null) failures.delete(url);
  else failures.set(url, { count: (failures.get(url)?.count ?? 0) + 1, reason });
  for (const listener of [...failureListeners]) listener();
}

async function request(url: string): Promise<unknown> {
  const r = await fetch(url);
  if (!r.ok) {
    // Keep what the server said went wrong, for the console.
    let detail = "";
    try {
      const body = (await r.json()) as { error?: unknown } | null;
      if (typeof body?.error === "string") detail = body.error;
    } catch {
      /* not JSON */
    }
    throw new Error(detail || `${url} → ${r.status}`);
  }
  return r.json();
}

/** One request; a failed one is asked again by the pages showing it, not here. */
function optionsOf<T>(url: string) {
  return {
    queryKey: keyOf(url),
    queryFn: () => request(url).then(
      (data) => { setFailure(url, null); return data as T; },
      (error: unknown) => {
        // fetch rejects with a TypeError when no answer came at all.
        setFailure(url, error instanceof TypeError ? "unreachable" : error instanceof Error ? error.message : String(error));
        console.warn(`Settings read ${url} failed; trying again quietly`, error);
        throw error;
      },
    ),
    retry: false,
  } as const;
}

/** The pause of a page whose read failed before it asks again. */
function untilNextTry(url: string, query: Query): number | false {
  if (!query.state.error) return false;
  return Math.min(RETRY_FIRST_MS * 2 ** Math.max(0, (failures.get(url)?.count ?? 1) - 1), RETRY_MAX_MS);
}

/** The last answer for `url`, however old; undefined before the first one. */
export function readCachedSettings<T = unknown>(url: string): T | undefined {
  return getQueryClient().getQueryData<T>(keyOf(url));
}

/** A fresh answer for `url`: the kept one while it is fresh, else a new read.
 *  Rejects when that read fails (the last answer stays kept). */
export async function cachedFetch<T = unknown>(url: string): Promise<T> {
  const answer = await getQueryClient().fetchQuery(optionsOf<T>(url));
  // A change came while it was read: it may be from before that change.
  return answerIsCurrent(keyOf(url)) ? answer : getQueryClient().fetchQuery(optionsOf<T>(url));
}

/** Read `url` ahead when its kept answer is missing or made old. Never rejects. */
export function prefetchSettings(url: string): Promise<void> {
  return cachedFetch(url).then(() => {}, () => {});
}

/** Read `url` again now, keeping the old answer on screen until the new one
 *  arrives. Resolves true when the new answer arrived; never rejects. */
export function refreshSettings(url: string): Promise<boolean> {
  invalidate(url);
  return cachedFetch(url).then(() => true, () => false);
}

/** Read `url` again as a page opens, for data that changes outside
 *  OpenProgram: joins a read already on its way (the one Settings opening or
 *  the page's own mount started) instead of sending a second one, and skips
 *  re-reading when an answer arrived within `maxAgeMs`. Resolves true when
 *  an answer is ready; never rejects. */
export function revalidateSettings(url: string, maxAgeMs = 0): Promise<boolean> {
  return getQueryClient().fetchQuery({ ...optionsOf(url), staleTime: maxAgeMs }).then(() => true, () => false);
}

/** Replace the kept answer for `url` (an answer a change returned, a quota
 *  frame folded in) and redraw every page showing it. */
export function setCachedSettings<T>(url: string, next: T | ((previous: T | undefined) => T | undefined)): void {
  const client = getQueryClient();
  const previous = client.getQueryData<T>(keyOf(url));
  const value = typeof next === "function" ? (next as (previous: T | undefined) => T | undefined)(previous) : next;
  if (value === undefined || value === previous) return;
  client.setQueryData(keyOf(url), value);
}

/** The next read of `url` (or every url `url` matches) goes to the network.
 *  The last answer stays shown until then. */
export function invalidate(url: string | RegExp): void {
  makeOld(getQueryClient(), ({ queryKey: [read, , address] }) => read === SETTINGS_READ
    && (typeof url === "string" ? address === url : url.test(String(address))), "none");
}

/** Forget every kept answer (tests start from nothing). */
export function invalidateAllSettings(): void {
  failures.clear();
  getQueryClient().removeQueries({ queryKey: [SETTINGS_READ] });
}

function observe(url: string, listener: () => void): () => void {
  return new QueryObserver(getQueryClient(), {
    ...optionsOf(url),
    notifyOnChangeProps: ["data"],
    refetchInterval: (query) => untilNextTry(url, query as Query),
  }).subscribe(listener);
}

/** Gives `take` the kept answer for `url` and every new one, for what draws
 *  nothing with it. Reads and retries as `useSettingsData` does. */
export function followSettings<T>(url: string, take: (answer: T) => void): () => void {
  const tell = () => { const answer = readCachedSettings<T>(url); if (answer !== undefined) take(answer); };
  const stop = observe(url, tell);
  tell();
  return stop;
}

/** The kept answer for `url`, redrawn whenever a new one arrives. Mounting
 *  reads when the answer is missing or made old, and a change while it is
 *  mounted reads again; a failed read is retried quietly while the page is
 *  mounted. `null` reads nothing. */
export function useSettingsData<T>(url: string | null): T | undefined {
  return useSettingsFact<T, T | undefined>(url, asRead);
}

const asRead = <T,>(answer: T | undefined) => answer;

/** One fact of the kept answer, redrawn when that fact is another one and not
 *  for every answer. `fact` is one function of its module and gives a plain
 *  value, or a part of the answer. */
export function useSettingsFact<T, V>(url: string | null, fact: (answer: T | undefined) => V): V {
  const subscribe = useCallback((listener: () => void) => (url ? observe(url, listener) : () => {}), [url]);
  const snapshot = useCallback(() => fact(url ? readCachedSettings<T>(url) : undefined), [url, fact]);
  return useSyncExternalStore(subscribe, snapshot, snapshot);
}

/** Why `url` could not be read while there is no answer for it: what the
 *  server said, "unreachable" when none came, "" when nothing failed. Kept
 *  while the read is repeated, until an answer arrives. */
export function useSettingsFailure(url: string): string {
  const subscribe = useCallback((listener: () => void) => {
    failureListeners.add(listener);
    return () => { failureListeners.delete(listener); };
  }, []);
  const snapshot = useCallback(
    () => (readCachedSettings(url) === undefined ? failures.get(url)?.reason ?? "" : ""), [url],
  );
  return useSyncExternalStore(subscribe, snapshot, snapshot);
}
