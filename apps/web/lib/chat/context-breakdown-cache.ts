import { onChanged, onMissedEverything } from "../net/ws/change-bus.ts";

export interface ClmContextTelemetry {
  mode: string;
  epoch_seq: number;
  archived_epochs: number;
  working_state_tokens: number;
  working_state_cap: number;
  pinned_tokens: number;
  pinned_cap: number;
  pinned_count?: number;
  directives_count?: number;
  staged_pins: number;
  staged_notes: number;
  staged_prunes: number;
  soft_warn_pct: number;
  soft_commit_pct: number;
}

export interface ContextBreakdown {
  messages?: number;
  system_prompt?: number;
  skills?: number;
  memory?: number;
  tools_schema?: number;
  tools_deferred_catalog?: number;
  mcp_tools?: number;
  mcp_tools_deferred?: number;
  unclassified?: number;
  classified_estimate?: number;
  classification_scale?: number;
  input_used?: number;
  free_space?: number | null;
  total_used?: number;
  /** ``null`` when the model's window is not known. */
  window?: number | null;
  basis?: string;
  cache_read?: number;
  cache_create?: number;
  cache_read_total?: number;
  cache_hit_rate?: number | null;
  last_turn_hit_rate?: number | null;
  clm?: ClmContextTelemetry;
  tools?: Array<{ name: string; tokens: number; deferred: boolean; description?: string }>;
  skills_detail?: Array<{ name: string; source: string; tokens: number }>;
  /** Each layer's MEMORY.md, with the text injected. */
  memory_detail?: Array<{ path: string; tokens: number; text?: string }>;
  /** The System prompt row by component (base, environment, AGENTS.md…). */
  system_detail?: Array<{ name: string; tokens: number; text?: string }>;
  mcp_detail?: Array<{
    server: string; name: string; tokens: number; deferred: boolean; description?: string;
  }>;
  /** Messages by kind, and the largest messages on the branch. */
  messages_detail?: {
    groups: Array<{ kind: string; tokens: number; count: number }>;
    top: Array<{ id: string; kind: string; tokens: number; preview: string }>;
  };
  context_window?: number | null;
  model?: string;
  error?: string;
}

const CACHE_LIMIT = 32;
const cache = new Map<string, ContextBreakdown>();
/** The newest read of each key: whether it asks for the numbers alone, and whether the parts moved on while it ran. */
const latestRequest = new Map<string, { figures: boolean; isOld?: boolean }>();
/** Snapshots whose parts moved on since they were read. They are shown until the open panel reads them again. */
const old = new Set<string>();
/** The conversations whose panel is open, each with how many show it. */
const shown = new Map<string, number>();
const listeners = new Set<() => void>();
let draftGeneration = 0;
const draftGenByKey = new Map<string, number>();

const bumpDraft = () => {
  draftGeneration += 1;
};
for (const topic of ["settings", "skills", "mcp", "memory"]) onChanged(topic, bumpDraft);
onMissedEverything(bumpDraft);

function cacheKey(sessionId: string | null, headId?: string | null): string | null {
  return sessionId ? JSON.stringify([sessionId, headId ?? null]) : null;
}

function notify(): void {
  for (const listener of listeners) listener();
}

function publish(key: string, value: ContextBreakdown, latestKey?: string): void {
  cache.delete(key);
  cache.set(key, value);
  old.delete(key);
  // A subscriber can already be reading this session before it knows the
  // head. Publish both keys within the same capacity limit and notify once.
  if (latestKey) {
    cache.delete(latestKey);
    cache.set(latestKey, value);
    old.delete(latestKey);
  }
  while (cache.size > CACHE_LIMIT) {
    const oldest = cache.keys().next().value;
    if (oldest === undefined) break;
    cache.delete(oldest);
    old.delete(oldest);
  }
  notify();
}

export function subscribeContextBreakdownCache(listener: () => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

/** A React snapshot read must not promote a key on unrelated notifications. */
export function peekContextBreakdownCache(
  sessionId: string,
  headId?: string | null,
): ContextBreakdown | null {
  return cache.get(JSON.stringify([sessionId, headId ?? null]))
    ?? cache.get(JSON.stringify([sessionId, null])) ?? null;
}

export function readContextBreakdownCache(
  sessionId: string | null,
  headId?: string | null,
): ContextBreakdown | null {
  const exact = cacheKey(sessionId, headId);
  if (!exact) return null;
  const hit = cache.get(exact);
  if (hit) {
    cache.delete(exact);
    cache.set(exact, hit);
    return hit;
  }
  if (!sessionId) return null;
  const latest = cache.get(JSON.stringify([sessionId, null]));
  return latest ?? null;
}

/** Whether this branch has its own snapshot. ``readContextBreakdownCache``
 *  also answers with the session's latest one, which may be another
 *  branch's: counted against that branch's model and window. */
export function hasContextBreakdown(sessionId: string, headId?: string | null): boolean {
  return cache.has(JSON.stringify([sessionId, headId ?? null]));
}

export function writeContextBreakdownCache(
  sessionId: string,
  headId: string | null | undefined,
  value: ContextBreakdown,
): void {
  publish(
    JSON.stringify([sessionId, headId ?? null]), value,
    headId != null ? JSON.stringify([sessionId, null]) : undefined,
  );
}

type ContextBreakdownFetcher = (
  url: string,
  init: { signal: AbortSignal },
) => Promise<{ json: () => Promise<ContextBreakdown> }>;

export async function refreshContextBreakdown(
  sessionId: string,
  headId: string | null | undefined,
  signal: AbortSignal,
  fetcher: ContextBreakdownFetcher = (url, init) => fetch(url, init),
  figures = false,
): Promise<ContextBreakdown | null> {
  const key = JSON.stringify([sessionId, headId ?? null]);
  const cached = peekContextBreakdownCache(sessionId, headId);
  const requestToken: { figures: boolean; isOld?: boolean } = { figures };
  latestRequest.set(key, requestToken);
  const isCurrent = () => latestRequest.get(key) === requestToken;
  const qs = [headId ? `head_id=${encodeURIComponent(headId)}` : "", figures ? "figures=1" : ""].filter(Boolean).join("&");
  try {
    const response = await fetcher(
      `/api/sessions/${encodeURIComponent(sessionId)}/context${qs && `?${qs}`}`,
      { signal },
    );
    if (signal.aborted || !isCurrent()) return null;
    const data = await response.json();
    if (signal.aborted || !isCurrent()) return null;
    if (data.error) return cached ?? data;
    writeContextBreakdownCache(sessionId, headId, data);
    if (requestToken.isOld) old.add(key).add(JSON.stringify([sessionId, null]));
    return data;
  } catch (error) {
    if (signal.aborted || !isCurrent()) return null;
    return cached ?? { error: String(error) };
  } finally {
    if (isCurrent()) {
      latestRequest.delete(key);
      if (requestToken.isOld && old.has(key) && shown.has(sessionId)) readContextParts(sessionId, headId);
    }
  }
}

// Opening a conversation reaches this from several places within a moment;
// one read serves them all.
const FOCUS_READ_WINDOW_MS = 1500;
const lastRead = new Map<string, number>();

function justRead(sessionId: string, key: string): boolean {
  const now = Date.now();
  if (now - (lastRead.get(key) ?? -Infinity) < FOCUS_READ_WINDOW_MS) return true;
  lastRead.set(key, now);
  // The answer for a named head is kept as the conversation's latest too.
  lastRead.set(JSON.stringify([sessionId, null]), now);
  return false;
}

/** What a conversation's context is made of may be another now: called when it is focused, when a
 *  turn ends and when its count moves. Only an open panel reads it again; without one the next
 *  opening does. `focus`: not when it was just read. */
export function warmContextBreakdown(
  sessionId: string | null,
  headId?: string | null,
  { focus = false }: { focus?: boolean } = {},
): void {
  if (!sessionId) return;
  const ofSession = `${JSON.stringify([sessionId]).slice(0, -1)},`;
  for (const key of cache.keys()) if (key.startsWith(ofSession)) old.add(key);
  for (const [key, request] of latestRequest) if (key.startsWith(ofSession)) request.isOld = true;
  const key = JSON.stringify([sessionId, headId ?? null]);
  if (!shown.has(sessionId) || latestRequest.get(key)?.figures === false) return;
  if (focus && justRead(sessionId, key)) return;
  void refreshContextBreakdown(sessionId, headId, new AbortController().signal);
}

/** Read the numbers of the ring, for a conversation whose read brought none. */
export function warmContextFigures(sessionId: string, headId?: string | null): void {
  const key = JSON.stringify([sessionId, headId ?? null]);
  if (latestRequest.has(key) || justRead(sessionId, key)) return;
  void refreshContextBreakdown(sessionId, headId, new AbortController().signal, undefined, true);
}

/** Read what the context is made of, unless it is here as it is now. */
export function readContextParts(sessionId: string, headId?: string | null): void {
  const key = JSON.stringify([sessionId, headId ?? null]);
  if (latestRequest.get(key)?.figures === false || (cache.get(key)?.tools != null && !old.has(key))) return;
  void refreshContextBreakdown(sessionId, headId, new AbortController().signal);
}

/** A panel opened on the conversation: its parts are read, and kept current until it closes. */
export function showContextParts(sessionId: string, headId?: string | null): () => void {
  shown.set(sessionId, (shown.get(sessionId) ?? 0) + 1);
  readContextParts(sessionId, headId);
  return () => {
    const left = (shown.get(sessionId) ?? 1) - 1;
    if (left) shown.set(sessionId, left);
    else shown.delete(sessionId);
  };
}

/** A chat with no session yet: the agent's system prompt and tools against
 *  the selected model, with the selected project's memory, from
 *  GET /api/context/draft. Keyed by model and project, so switching either
 *  refetches. */
function draftKey(provider?: string, model?: string, projectId?: string | null): string {
  return JSON.stringify(["__draft__", provider || "", model || "", projectId || ""]);
}

export function readDraftContextBreakdown(
  provider?: string,
  model?: string,
  projectId?: string | null,
): ContextBreakdown | null {
  return cache.get(draftKey(provider, model, projectId)) ?? null;
}

/** A draft's first message was accepted and the draft became a session
 *  (the server adopts the draft's key as the session id). The conversation
 *  and its content are the same, so the draft's estimate stands for the
 *  session until its context_stats replace it: the ring never drops to 0
 *  or loses its window in between. A session that already has a snapshot
 *  keeps it. */
export function adoptDraftContextBreakdown(
  sessionId: string,
  provider?: string,
  model?: string,
  projectId?: string | null,
): void {
  const draft = readDraftContextBreakdown(provider, model, projectId);
  if (draft && !readContextBreakdownCache(sessionId)) {
    writeContextBreakdownCache(sessionId, null, draft);
  }
  warmContextBreakdown(sessionId, null, { focus: true });
}

/** Read a draft's estimate unless it is here: the numbers of the ring, or with `parts` all the panel shows. */
export function warmDraftContextBreakdown(
  provider?: string,
  model?: string,
  projectId?: string | null,
  { parts = false }: { parts?: boolean } = {},
): void {
  const key = draftKey(provider, model, projectId);
  const running = latestRequest.get(key);
  if (running && !(parts && running.figures)) return;
  const known = cache.get(key);
  if (known && draftGenByKey.get(key) === draftGeneration && !(parts && known.tools == null)) return;
  const gen = draftGeneration;
  const token = { figures: !parts };
  latestRequest.set(key, token);
  const qs = new URLSearchParams({ provider: provider || "", model: model || "" });
  if (!parts) qs.set("figures", "1");
  if (projectId) qs.set("project_id", projectId);
  void fetch(`/api/context/draft?${qs}`)
    .then((response) => response.json() as Promise<ContextBreakdown>)
    .then((data) => {
      if (latestRequest.get(key) === token && !data.error) {
        draftGenByKey.set(key, gen);
        publish(key, data);
      }
    })
    .catch(() => undefined)
    .finally(() => {
      if (latestRequest.get(key) === token) latestRequest.delete(key);
    });
}
