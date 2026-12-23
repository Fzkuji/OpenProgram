import { withoutPrivateChats } from "@/lib/chat/private-chats";
import type { PendingChannelChoice } from "@/lib/runtime-bridge/actions/draft-channel-choice";
import type { ComposerSettings } from "@/lib/session-store/types";
import { pendingTransfers } from "@/lib/tabs/transfer/pending-transfer-projection";

export interface PersistedSessionDraftState {
  version: 1;
  composerDrafts: Record<string, string>;
  composerSettingsBySession: Record<string, ComposerSettings>;
  pendingProjectsByChat: Record<string, string>;
  draftChannelChoices: Record<string, PendingChannelChoice>;
}

const emptyState = (): PersistedSessionDraftState => ({
  version: 1,
  composerDrafts: {},
  composerSettingsBySession: {},
  pendingProjectsByChat: {},
  draftChannelChoices: {},
});

function desktopWindowId(): string | null {
  if (typeof window === "undefined") return null;
  const bridge = window.openprogramDesktop;
  if (!bridge?.isDesktop) return null;
  return typeof bridge.windowId === "string" && bridge.windowId
    ? bridge.windowId
    : "main";
}

function resolvedWindowId(windowId?: string | null): string {
  return windowId || desktopWindowId() || "main";
}

export function sessionDraftStorageKey(windowId?: string | null): string {
  return `openprogram.sessionDraftState:${resolvedWindowId(windowId)}`;
}

function restoreMapKey<T>(
  current: Record<string, T>,
  before: Record<string, T>,
  key: string,
): Record<string, T> {
  const next = { ...current };
  if (Object.prototype.hasOwnProperty.call(before, key)) next[key] = before[key];
  else delete next[key];
  return next;
}

function committedSessionProjection(
  state: PersistedSessionDraftState,
): PersistedSessionDraftState {
  let projected = state;
  for (const entry of pendingTransfers().reverse()) {
    for (const { chatKey } of entry.payload.chats) {
      projected = {
        version: 1,
        composerDrafts: restoreMapKey(
          projected.composerDrafts,
          entry.beforeSession.composerDrafts,
          chatKey,
        ),
        composerSettingsBySession: restoreMapKey(
          projected.composerSettingsBySession,
          entry.beforeSession.composerSettingsBySession,
          chatKey,
        ),
        pendingProjectsByChat: restoreMapKey(
          projected.pendingProjectsByChat,
          entry.beforeSession.pendingProjectsByChat,
          chatKey,
        ),
        draftChannelChoices: restoreMapKey(
          projected.draftChannelChoices,
          entry.beforeSession.draftChannelChoices,
          chatKey,
        ),
      };
    }
  }
  return projected;
}

function record(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value)
    ? value as Record<string, unknown>
    : {};
}

/** Keep the window's drafts and controls. The Worker's resolved branch
 *  settings can include every model default, tool and permission rule.
 *  Before the next branch read only the search control uses that response,
 *  to show its origin and inherited value. Live settings and transfer
 *  journals keep the full response. */
export function serializeSessionDraftState(
  state: Omit<PersistedSessionDraftState, "version">,
): string {
  const controls = { ...state.composerSettingsBySession };
  for (const [sid, settings] of Object.entries(controls)) {
    const resolved = settings?.resolved;
    if (!resolved) continue;
    const source = resolved.sources?.web_search;
    const value = resolved.values?.web_search;
    const inherited = resolved.inherited?.web_search;
    controls[sid] = {
      ...settings,
      resolved: typeof source === "string" ? {
        sources: { web_search: source },
        ...(value !== undefined ? { values: { web_search: value } } : {}),
        ...(inherited !== undefined ? { inherited: { web_search: inherited } } : {}),
      } : undefined,
    };
  }
  return JSON.stringify({
    version: 1,
    composerDrafts: withoutPrivateChats(state.composerDrafts),
    composerSettingsBySession: controls,
    pendingProjectsByChat: state.pendingProjectsByChat,
    draftChannelChoices: state.draftChannelChoices,
  } satisfies PersistedSessionDraftState);
}

function parseState(raw: string | null): PersistedSessionDraftState | null {
  if (!raw) return null;
  try {
    const parsed = JSON.parse(raw) as Partial<PersistedSessionDraftState>;
    if (parsed?.version !== 1) return null;
    return {
      version: 1,
      composerDrafts: record(parsed.composerDrafts) as Record<string, string>,
      composerSettingsBySession: record(
        parsed.composerSettingsBySession,
      ) as Record<string, ComposerSettings>,
      pendingProjectsByChat: record(
        parsed.pendingProjectsByChat,
      ) as Record<string, string>,
      draftChannelChoices: record(
        parsed.draftChannelChoices,
      ) as Record<string, PendingChannelChoice>,
    };
  } catch {
    return null;
  }
}

function readLegacyDrafts(): Record<string, string> {
  try {
    const parsed = JSON.parse(localStorage.getItem("composerDrafts") ?? "null");
    return parsed?.v === 1 ? record(parsed.drafts) as Record<string, string> : {};
  } catch {
    return {};
  }
}

function readLegacySettings(): Record<string, ComposerSettings> {
  try {
    const parsed = JSON.parse(localStorage.getItem("composerSettings") ?? "null");
    return parsed?.v === 1
      ? record(parsed.map) as Record<string, ComposerSettings>
      : {};
  } catch {
    return {};
  }
}

export function readSessionDraftState(): PersistedSessionDraftState {
  if (typeof window === "undefined") return emptyState();
  // A coalesced keystroke write is still in memory: land it first, so every
  // read (and the read-modify-write in updateSessionDraftState) sees it.
  flushSessionDraftState();
  const key = sessionDraftStorageKey();
  let stored: string | null;
  try {
    stored = localStorage.getItem(key);
  } catch {
    return emptyState();
  }
  const current = parseState(stored);
  if (current) {
    if (
      (desktopWindowId() ?? "main") === "main"
      && pendingTransfers().length === 0
    ) {
      try {
        localStorage.removeItem("composerDrafts");
        localStorage.removeItem("composerSettings");
      } catch {
        /* retry on the next read */
      }
    }
    return current;
  }
  if ((desktopWindowId() ?? "main") !== "main") return emptyState();

  const composerDrafts = readLegacyDrafts();
  const composerSettingsBySession = readLegacySettings();
  if (
    Object.keys(composerDrafts).length === 0
    && Object.keys(composerSettingsBySession).length === 0
  ) return emptyState();

  const migrated = {
    ...emptyState(),
    composerDrafts,
    composerSettingsBySession,
  };
  if (pendingTransfers().length > 0) return migrated;
  const serialized = serializeSessionDraftState(migrated);
  try {
    localStorage.setItem(key, serialized);
    if (localStorage.getItem(key) !== serialized) return migrated;
    localStorage.removeItem("composerDrafts");
    localStorage.removeItem("composerSettings");
  } catch {
    return migrated;
  }
  return migrated;
}

export function replaceSessionDraftState(
  state: PersistedSessionDraftState,
): boolean {
  if (typeof window === "undefined") return false;
  const key = sessionDraftStorageKey();
  // This value replaces the whole state, so a queued older one for the same
  // window must not land after it.
  cancelSessionDraftWrite(key);
  flushSessionDraftState();
  return writeSessionDraftState(key, state);
}

function writeSessionDraftState(
  key: string,
  state: PersistedSessionDraftState,
): boolean {
  try {
    const serialized = serializeSessionDraftState(committedSessionProjection(state));
    // Unchanged drafts are not rewritten (each write also wakes every other
    // window's storage listeners). A changed one is read back: tab transfers
    // treat a write that did not land as a failed step.
    if (localStorage.getItem(key) === serialized) return true;
    localStorage.setItem(key, serialized);
    return localStorage.getItem(key) === serialized;
  } catch {
    return false;
  }
}

export function updateSessionDraftState(
  update: (state: PersistedSessionDraftState) => PersistedSessionDraftState,
): PersistedSessionDraftState {
  const next = update(readSessionDraftState());
  replaceSessionDraftState(next);
  return next;
}

/*
 * Typing coalesces. A keystroke updates the in-memory draft at once, but the
 * per-window state is written once the composer has been quiet for
 * DRAFT_WRITE_QUIET_MS, and at least every DRAFT_WRITE_MAX_WAIT_MS while
 * typing goes on. Any read of the state, any other write, page hide,
 * visibility hidden and beforeunload write it at once, so the most a crash
 * (not a quit) can lose is the last DRAFT_WRITE_MAX_WAIT_MS of typing.
 */
export const DRAFT_WRITE_QUIET_MS = 300;
export const DRAFT_WRITE_MAX_WAIT_MS = 1000;

const queuedWrites = new Map<string, PersistedSessionDraftState>();
let quietTimer: ReturnType<typeof setTimeout> | null = null;
let maxWaitTimer: ReturnType<typeof setTimeout> | null = null;
let flushOnHideInstalled = false;

function clearTimers(): void {
  if (quietTimer !== null) clearTimeout(quietTimer);
  if (maxWaitTimer !== null) clearTimeout(maxWaitTimer);
  quietTimer = null;
  maxWaitTimer = null;
}

function installFlushOnHide(): void {
  if (flushOnHideInstalled || typeof window === "undefined") return;
  flushOnHideInstalled = true;
  const flush = () => {
    flushSessionDraftState();
  };
  window.addEventListener("pagehide", flush);
  window.addEventListener("beforeunload", flush);
  if (typeof document !== "undefined") {
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "hidden") flush();
    });
  }
}

/** Write every queued draft state now. False when one did not land. */
export function flushSessionDraftState(): boolean {
  clearTimers();
  if (queuedWrites.size === 0) return true;
  const writes = [...queuedWrites];
  queuedWrites.clear();
  let landed = true;
  for (const [key, state] of writes) {
    if (!writeSessionDraftState(key, state)) landed = false;
  }
  return landed;
}

/** Drop a queued write for this window's key (its storage is being discarded). */
export function cancelSessionDraftWrite(key: string): void {
  queuedWrites.delete(key);
  if (queuedWrites.size === 0) clearTimers();
}

/**
 * The keystroke path: apply the update to the newest state (queued or
 * stored) and write it after the composer goes quiet.
 */
export function queueSessionDraftState(
  update: (state: PersistedSessionDraftState) => PersistedSessionDraftState,
): PersistedSessionDraftState {
  if (typeof window === "undefined") return update(emptyState());
  const key = sessionDraftStorageKey();
  const queued = queuedWrites.get(key);
  let base: PersistedSessionDraftState;
  if (queued) {
    base = queued;
  } else {
    base = readSessionDraftState();
  }
  const next = update(base);
  queuedWrites.set(key, next);
  installFlushOnHide();
  if (quietTimer !== null) clearTimeout(quietTimer);
  quietTimer = setTimeout(flushSessionDraftState, DRAFT_WRITE_QUIET_MS);
  if (maxWaitTimer === null) {
    maxWaitTimer = setTimeout(flushSessionDraftState, DRAFT_WRITE_MAX_WAIT_MS);
  }
  return next;
}
