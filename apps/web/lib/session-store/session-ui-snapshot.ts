/**
 * Coalesced compact Frame-0 UI hydration envelope stored in `localStorage`
 * under a single key (`op_ui_hydration_v1`), plus in-memory `session_loaded`
 * seeds. All mutations update in-memory structures synchronously and flush
 * lazily to `localStorage` (debounced 1.5s + pagehide/visibilitychange), so
 * chat switches and cold boot incur zero synchronous `localStorage.setItem`
 * stalls or redundant serialization.
 */
import { rememberAddedNames, type Harness } from "../models/harnesses.ts";
import { isPrivateChat } from "../chat/private-chats.ts";
import { readLocal, removeLocal, writeLocal } from "../storage/local-storage.ts";

export interface SessionUiSnapshot {
  harness?: string | null;
  harness_agent?: string | null;
  provider?: string | null;
  model?: string | null;
  permission_mode?: string | null;
  external_permission_preset?: string | null;
  sandbox?: boolean | null;
  updatedAt: number;
}

export interface CachedAgentSummary {
  id: string;
  name?: string;
  default?: boolean;
  avatar?: Record<string, unknown>;
  always_on?: boolean;
}

interface HydrationEnvelope {
  sessions?: [string, SessionUiSnapshot][];
  harnesses?: Harness[];
  agents?: CachedAgentSummary[];
  modelNames?: Record<string, string>;
  antigravityPreset?: string | null;
}

const HYDRATION_STORAGE_KEY = "op_ui_hydration_v1";
const LEGACY_KEYS = [
  "op_session_ui_snapshots_v1",
  "op_local_harnesses_v1",
  "op_agents_v1",
  "op_picker_models_v1",
  "op_antigravity_preset",
];
const MAX_SNAPSHOT_ENTRIES = 64;
const MAX_MODEL_NAME_ENTRIES = 200;

let hydrated = false;
let snapshotCache = new Map<string, SessionUiSnapshot>();
let cachedHarnesses: Harness[] | undefined;
let cachedAgentSummaries: CachedAgentSummary[] | undefined;
let cachedModelNames: Record<string, string> | undefined;
let cachedAntigravityPreset: string | null = null;

let dirty = false;
let lastPersistedRaw: string | null = null;
let lifecycleHooked = false;

const presetListeners = new Set<(value: string | null) => void>();

function hydrate(): void {
  if (hydrated) return;
  hydrated = true;
  snapshotCache = new Map();
  cachedHarnesses = undefined;
  cachedAgentSummaries = undefined;
  cachedModelNames = undefined;
  cachedAntigravityPreset = null;
  lastPersistedRaw = null;

  try {
    const raw = readLocal(HYDRATION_STORAGE_KEY);
    if (!raw) return;
    lastPersistedRaw = raw;
    const parsed = JSON.parse(raw) as HydrationEnvelope | null;
    if (!parsed || typeof parsed !== "object") return;

    if (Array.isArray(parsed.sessions)) {
      for (const item of parsed.sessions) {
        if (!Array.isArray(item) || item.length !== 2) continue;
        const [id, entry] = item;
        if (typeof id !== "string" || !id || !entry || typeof entry !== "object") continue;
        snapshotCache.set(id, entry as SessionUiSnapshot);
        if (snapshotCache.size >= MAX_SNAPSHOT_ENTRIES) break;
      }
    }
    if (Array.isArray(parsed.harnesses) && parsed.harnesses.length > 0) {
      const valid = parsed.harnesses.filter(
        (h): h is Harness => Boolean(h && typeof h === "object" && typeof h.id === "string"),
      );
      if (valid.length > 0) {
        cachedHarnesses = valid;
        rememberAddedNames(valid);
      }
    }
    if (Array.isArray(parsed.agents) && parsed.agents.length > 0) {
      const valid = parsed.agents.filter(
        (a): a is CachedAgentSummary => Boolean(a && typeof a === "object" && typeof a.id === "string"),
      );
      if (valid.length > 0) cachedAgentSummaries = valid;
    }
    if (parsed.modelNames && typeof parsed.modelNames === "object" && !Array.isArray(parsed.modelNames)) {
      cachedModelNames = parsed.modelNames;
    }
    if (typeof parsed.antigravityPreset === "string" && parsed.antigravityPreset.trim()) {
      cachedAntigravityPreset = parsed.antigravityPreset.trim();
    }
  } catch {
    /* ignore malformed storage */
  }
}

function buildEnvelope(): HydrationEnvelope {
  const envelope: HydrationEnvelope = {};
  if (snapshotCache.size > 0) envelope.sessions = Array.from(snapshotCache.entries());
  if (cachedHarnesses && cachedHarnesses.length > 0) envelope.harnesses = cachedHarnesses;
  if (cachedAgentSummaries && cachedAgentSummaries.length > 0) envelope.agents = cachedAgentSummaries;
  if (cachedModelNames && Object.keys(cachedModelNames).length > 0) envelope.modelNames = cachedModelNames;
  if (cachedAntigravityPreset) envelope.antigravityPreset = cachedAntigravityPreset;
  return envelope;
}

function ensureLifecycleHooks(): void {
  if (lifecycleHooked || typeof window === "undefined") return;
  lifecycleHooked = true;
  window.addEventListener("pagehide", () => {
    flushSessionUiSnapshots();
  });
  if (typeof document !== "undefined") {
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "hidden") flushSessionUiSnapshots();
    });
  }
}

export function flushSessionUiSnapshots(): void {
  if (!dirty) return;
  dirty = false;
  try {
    const raw = JSON.stringify(buildEnvelope());
    if (raw === lastPersistedRaw) return;
    if (writeLocal(HYDRATION_STORAGE_KEY, raw)) lastPersistedRaw = raw;
  } catch {
    /* ignore quota / storage errors */
  }
}

function scheduleFlush(): void {
  dirty = true;
  ensureLifecycleHooks();
}

export function readSessionUiSnapshot(sessionId: string | null | undefined): SessionUiSnapshot | null {
  if (!sessionId) return null;
  hydrate();
  return snapshotCache.get(sessionId) ?? null;
}

export function writeSessionUiSnapshot(
  sessionId: string | null | undefined,
  patch: Partial<Omit<SessionUiSnapshot, "updatedAt">>,
): void {
  if (!sessionId || isPrivateChat(sessionId)) return;
  hydrate();
  const prev = snapshotCache.get(sessionId);
  const next: SessionUiSnapshot = {
    ...(prev ?? {}),
    updatedAt: Date.now(),
  };
  let changed = !prev;
  for (const key of [
    "harness",
    "harness_agent",
    "provider",
    "model",
    "permission_mode",
    "external_permission_preset",
    "sandbox",
  ] as const) {
    if (patch[key] !== undefined && next[key] !== patch[key]) {
      (next as unknown as Record<string, unknown>)[key] = patch[key];
      changed = true;
    }
  }
  if (!changed) return;
  if (snapshotCache.has(sessionId)) snapshotCache.delete(sessionId);
  snapshotCache.set(sessionId, next);
  while (snapshotCache.size > MAX_SNAPSHOT_ENTRIES) {
    const oldest = snapshotCache.keys().next().value;
    if (oldest === undefined) break;
    snapshotCache.delete(oldest);
  }
  scheduleFlush();
}

export function clearSessionUiSnapshots(): void {
  hydrated = true;
  snapshotCache = new Map();
  cachedHarnesses = undefined;
  cachedAgentSummaries = undefined;
  cachedModelNames = undefined;
  cachedAntigravityPreset = null;
  dirty = false;
  lastPersistedRaw = null;
  removeLocal(HYDRATION_STORAGE_KEY);
  for (const legacy of LEGACY_KEYS) removeLocal(legacy);
}

export function readCachedLocalHarnesses(): Harness[] | undefined {
  hydrate();
  return cachedHarnesses;
}

export function writeCachedLocalHarnesses(harnesses: Harness[]): void {
  if (!Array.isArray(harnesses)) return;
  hydrate();
  const compact: Harness[] = harnesses
    .filter((h): h is Harness => Boolean(h && typeof h === "object" && typeof h.id === "string"))
    .map((h) => ({
      id: h.id,
      provider: h.provider,
      label: h.label,
      installed: h.installed,
      version: h.version,
      signedIn: h.signedIn,
      ...(h.keepsPrivateCopy ? { keepsPrivateCopy: true } : {}),
      // What it still needs shows with the chat, before the listing is read again.
      ...(h.signIn ? { signIn: h.signIn } : {}),
      ...(h.missingEnv?.length ? { missingEnv: h.missingEnv } : {}),
      ...(h.setup ? { setup: h.setup } : {}),
      models: Array.isArray(h.models)
        ? h.models.map((m) => ({
            id: m.id,
            label: m.label,
            default: m.default,
            efforts: Array.isArray(m.efforts) ? m.efforts : [],
            ...(m.default_effort !== undefined ? { default_effort: m.default_effort } : {}),
            ...(m.provider ? { provider: m.provider } : {}),
            ...(m.resolved_model ? { resolved_model: m.resolved_model } : {}),
            ...(Array.isArray(m.variants) && m.variants.length
              ? {
                  variants: m.variants.map((v) => ({
                    id: v.id,
                    label: v.label,
                    ...(v.default !== undefined ? { default: v.default } : {}),
                    ...(v.provider ? { provider: v.provider } : {}),
                  })),
                }
              : {}),
          }))
        : [],
      agents: Array.isArray(h.agents)
        ? h.agents.map((a) => ({
            id: a.id,
            label: a.label,
            kind: a.kind,
            ...(a.default !== undefined ? { default: a.default } : {}),
          }))
        : [],
    }));
  if (compact.length === 0) return;
  if (cachedHarnesses && JSON.stringify(cachedHarnesses) === JSON.stringify(compact)) return;
  cachedHarnesses = compact;
  scheduleFlush();
}

export function readCachedAgentSummaries(): CachedAgentSummary[] | undefined {
  hydrate();
  return cachedAgentSummaries;
}

export function writeCachedAgentSummaries(
  agents: ReadonlyArray<{
    id?: unknown;
    name?: unknown;
    default?: unknown;
    avatar?: unknown;
    always_on?: { enabled?: unknown } | boolean | null;
  }>,
): void {
  if (!Array.isArray(agents)) return;
  hydrate();
  const compact: CachedAgentSummary[] = [];
  for (const a of agents) {
    if (!a || typeof a !== "object" || typeof a.id !== "string" || !a.id) continue;
    const alwaysOn = typeof a.always_on === "boolean"
      ? a.always_on
      : Boolean(a.always_on && typeof a.always_on === "object" && a.always_on.enabled);
    compact.push({
      id: a.id,
      ...(typeof a.name === "string" && a.name ? { name: a.name } : {}),
      ...(a.default ? { default: true } : {}),
      ...(a.avatar && typeof a.avatar === "object" ? { avatar: a.avatar as Record<string, unknown> } : {}),
      ...(alwaysOn ? { always_on: true } : {}),
    });
  }
  if (compact.length === 0) return;
  if (cachedAgentSummaries && JSON.stringify(cachedAgentSummaries) === JSON.stringify(compact)) return;
  cachedAgentSummaries = compact;
  scheduleFlush();
}

export function readCachedModelNames(): Record<string, string> | undefined {
  hydrate();
  return cachedModelNames;
}

export function writeCachedModelNames(
  models: ReadonlyArray<{ provider?: string; id?: string; name?: string }>,
): void {
  if (!Array.isArray(models)) return;
  hydrate();
  const next: Record<string, string> = {};
  let count = 0;
  for (const m of models) {
    if (count >= MAX_MODEL_NAME_ENTRIES) break;
    if (!m || typeof m.id !== "string" || !m.id) continue;
    if (typeof m.name !== "string" || !m.name || m.name === m.id) continue;
    const key = m.provider ? `${m.provider}:${m.id}` : m.id;
    next[key] = m.name;
    count += 1;
  }
  if (count === 0) return;
  if (cachedModelNames && JSON.stringify(cachedModelNames) === JSON.stringify(next)) return;
  cachedModelNames = next;
  scheduleFlush();
}

/* ===== In-memory session_loaded hydration seeds ================== */

const MAX_SEEDED_KEYS = 128;

export function getAntigravityPreset(): string | null {
  hydrate();
  return cachedAntigravityPreset;
}

export function subscribeAntigravityPreset(listener: (value: string | null) => void): () => void {
  presetListeners.add(listener);
  return () => { presetListeners.delete(listener); };
}

export function seedAntigravityPreset(preset: string | null): void {
  hydrate();
  const normalized = typeof preset === "string" && preset ? preset : null;
  if (cachedAntigravityPreset !== normalized) {
    cachedAntigravityPreset = normalized;
    scheduleFlush();
  }
  for (const listener of presetListeners) listener(normalized);
}

const seededPermissionKeys = new Set<string>();

function seedKey(sessionId: string, branchId: string | null): string {
  return `${sessionId}\0${branchId ?? ""}`;
}

export function seedSessionPermissionLoaded(sessionId: string, branchId: string | null): void {
  if (!sessionId) return;
  const k = seedKey(sessionId, branchId);
  if (seededPermissionKeys.has(k)) seededPermissionKeys.delete(k);
  seededPermissionKeys.add(k);
  while (seededPermissionKeys.size > MAX_SEEDED_KEYS) {
    const oldest = seededPermissionKeys.values().next().value;
    if (oldest === undefined) break;
    seededPermissionKeys.delete(oldest);
  }
}

export function isSessionPermissionSeeded(sessionId: string, branchId: string | null): boolean {
  return !!sessionId && seededPermissionKeys.has(seedKey(sessionId, branchId));
}

export function clearSeededPermissionLoaded(): void {
  seededPermissionKeys.clear();
}

export interface SeededSandboxAvailability {
  available: boolean;
  reason: string | null;
  /** The sandbox of this computer limits writing, but not reading or the network. */
  writesOnly?: true;
}

const seededSandboxByKey = new Map<string, SeededSandboxAvailability>();
const sandboxListeners = new Map<string, Set<(state: SeededSandboxAvailability) => void>>();

export function seedSandboxState(
  sessionId: string,
  branchId: string | null,
  data: {
    sandbox?: boolean; sandbox_available?: boolean; sandbox_unavailable_reason?: string | null;
    sandbox_limits_writing_only?: boolean;
  },
): void {
  if (!sessionId) return;
  const k = seedKey(sessionId, branchId);
  const next: SeededSandboxAvailability = {
    available: data.sandbox_available !== false,
    reason: data.sandbox_unavailable_reason ?? null,
    ...(data.sandbox_limits_writing_only ? { writesOnly: true as const } : {}),
  };
  if (seededSandboxByKey.has(k)) seededSandboxByKey.delete(k);
  seededSandboxByKey.set(k, next);
  while (seededSandboxByKey.size > MAX_SEEDED_KEYS) {
    const oldest = seededSandboxByKey.keys().next().value;
    if (oldest === undefined) break;
    seededSandboxByKey.delete(oldest);
  }
  if (typeof data.sandbox === "boolean") {
    writeSessionUiSnapshot(sessionId, { sandbox: data.sandbox });
  }
  const listeners = sandboxListeners.get(k);
  if (listeners) {
    for (const listener of listeners) listener(next);
  }
}

export function readSeededSandboxState(
  sessionId: string | null | undefined,
  branchId: string | null,
): SeededSandboxAvailability | undefined {
  if (!sessionId) return undefined;
  return seededSandboxByKey.get(seedKey(sessionId, branchId));
}

export function subscribeSeededSandboxState(
  sessionId: string | null | undefined,
  branchId: string | null,
  listener: (state: SeededSandboxAvailability) => void,
): () => void {
  if (!sessionId) return () => {};
  const k = seedKey(sessionId, branchId);
  let set = sandboxListeners.get(k);
  if (!set) {
    set = new Set();
    sandboxListeners.set(k, set);
  }
  set.add(listener);
  return () => {
    set?.delete(listener);
    if (set && set.size === 0) sandboxListeners.delete(k);
  };
}

export function clearSeededSandboxState(): void {
  seededSandboxByKey.clear();
  sandboxListeners.clear();
}
