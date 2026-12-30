/**
 * Ephemeral mid-generation tool-call & SpeculativeReadPool live state
 * (`tool_preparing` frames). Never persisted to SQLite or transcript rows:
 * entries reconcile cleanly by `tool_call_id` when real tool execution begins
 * and clear on turn end, error, retry restart, abort, or disconnect.
 */
import { useSyncExternalStore } from "react";

export type ToolPreparingPhase = "preparing" | "speculative_running" | "ready";

export interface ToolPreparingEvent {
  type?: string;
  tool_call_id?: string | null;
  tool?: string | null;
  phase?: ToolPreparingPhase | "clear" | string;
  input?: string | null;
  target_hint?: string | null;
  bytes?: number | null;
  lines?: number | null;
}

export interface ToolPreparingEntry {
  tool_call_id: string;
  tool: string;
  phase: ToolPreparingPhase;
  input?: string;
  target_hint?: string;
  bytes?: number;
  lines?: number;
  updatedAt: number;
}

const MAX_ROWS = 32;
const MAX_ENTRIES_PER_ROW = 32;
const HIDDEN_TOOLS = new Set([
  "task_start",
  "task_step",
  "task_list",
  "__openprogram_submit_json",
]);
const PHASE_RANK: Record<ToolPreparingPhase, number> = {
  preparing: 0,
  ready: 1,
  speculative_running: 2,
};

const EMPTY: readonly ToolPreparingEntry[] = Object.freeze([]);
const byRow = new Map<string, ToolPreparingEntry[]>();
const sessionCache = new Map<string, readonly ToolPreparingEntry[]>();
const listeners = new Set<() => void>();

const keyOf = (sessionId: string | undefined, rowId: string | undefined) =>
  `${sessionId ?? ""}\u0000${rowId ?? ""}`;

const sessionOfKey = (key: string) => {
  const sep = key.indexOf("\u0000");
  return sep >= 0 ? key.slice(0, sep) : key;
};

const invalidateSession = (sessionId: string | undefined) => {
  if (sessionId) sessionCache.delete(sessionId);
};

const tell = () => {
  for (const listener of listeners) listener();
};

function normalizePhase(raw: unknown): ToolPreparingPhase | "clear" {
  if (raw === "clear" || raw === "speculative_running" || raw === "ready" || raw === "preparing") {
    return raw;
  }
  return "preparing";
}

function positiveInt(raw: unknown): number | undefined {
  return typeof raw === "number" && Number.isFinite(raw) && raw > 0 ? Math.floor(raw) : undefined;
}

function nonEmptyString(raw: unknown): string | undefined {
  return typeof raw === "string" && raw.trim() ? raw : undefined;
}

function removeCallIdFromKey(key: string, callId: string): boolean {
  const list = byRow.get(key);
  if (!list) return false;
  const next = list.filter((entry) => entry.tool_call_id !== callId);
  if (next.length === list.length) return false;
  if (next.length === 0) byRow.delete(key);
  else byRow.set(key, next);
  return true;
}

export function noteToolPreparing(
  sessionId: string | undefined,
  rowId: string | undefined,
  event: ToolPreparingEvent,
): void {
  if (!sessionId) return;
  const phase = normalizePhase(event.phase);
  const callId = nonEmptyString(event.tool_call_id) ?? "";
  if (phase === "clear") {
    if (callId) {
      let changed = false;
      if (rowId) {
        changed = removeCallIdFromKey(keyOf(sessionId, rowId), callId) || changed;
        changed = removeCallIdFromKey(keyOf(sessionId, ""), callId) || changed;
      } else {
        const prefix = `${sessionId}\u0000`;
        for (const key of [...byRow.keys()]) {
          if (key.startsWith(prefix)) {
            changed = removeCallIdFromKey(key, callId) || changed;
          }
        }
      }
      if (changed) {
        invalidateSession(sessionId);
        tell();
      }
      return;
    }
    if (rowId) clearToolPreparingForRow(sessionId, rowId);
    else clearToolPreparingForSession(sessionId);
    return;
  }

  const tool = nonEmptyString(event.tool);
  if (!callId || !tool || HIDDEN_TOOLS.has(tool)) return;

  const key = keyOf(sessionId, rowId);
  if (rowId) removeCallIdFromKey(keyOf(sessionId, ""), callId);
  const prevList = byRow.get(key) ?? [];
  const existingIdx = prevList.findIndex((entry) => entry.tool_call_id === callId);
  const prev = existingIdx >= 0 ? prevList[existingIdx] : undefined;
  const nextPhase = prev && PHASE_RANK[prev.phase] > PHASE_RANK[phase] ? prev.phase : phase;
  const input = nonEmptyString(event.input) ?? prev?.input;
  const targetHint = nonEmptyString(event.target_hint) ?? prev?.target_hint;
  const bytes = positiveInt(event.bytes) ?? prev?.bytes;
  const lines = positiveInt(event.lines) ?? prev?.lines;

  const updated: ToolPreparingEntry = {
    tool_call_id: callId,
    tool,
    phase: nextPhase,
    ...(input !== undefined ? { input } : {}),
    ...(targetHint !== undefined ? { target_hint: targetHint } : {}),
    ...(bytes !== undefined ? { bytes } : {}),
    ...(lines !== undefined ? { lines } : {}),
    updatedAt: Date.now(),
  };

  let nextList: ToolPreparingEntry[];
  if (existingIdx >= 0) {
    nextList = [...prevList];
    nextList[existingIdx] = updated;
  } else {
    nextList = [...prevList, updated];
    if (nextList.length > MAX_ENTRIES_PER_ROW) {
      nextList = nextList.slice(nextList.length - MAX_ENTRIES_PER_ROW);
    }
  }

  byRow.delete(key);
  byRow.set(key, nextList);
  invalidateSession(sessionId);
  while (byRow.size > MAX_ROWS) {
    const oldest = byRow.keys().next().value;
    if (oldest === undefined) break;
    byRow.delete(oldest);
    invalidateSession(sessionOfKey(oldest));
  }
  tell();
}

export function reconcileToolPreparing(
  sessionId: string | undefined,
  rowId: string | undefined,
  toolCallIds: Iterable<string>,
): void {
  if (!sessionId || byRow.size === 0) return;
  const ids = new Set<string>();
  for (const id of toolCallIds) {
    if (typeof id === "string" && id) ids.add(id);
  }
  if (ids.size === 0) return;

  let changed = false;
  const keys = rowId
    ? [keyOf(sessionId, rowId), keyOf(sessionId, "")]
    : [...byRow.keys()].filter((key) => key.startsWith(`${sessionId}\u0000`));
  for (const key of keys) {
    const list = byRow.get(key);
    if (!list) continue;
    const next = list.filter((entry) => !ids.has(entry.tool_call_id));
    if (next.length === list.length) continue;
    changed = true;
    if (next.length === 0) byRow.delete(key);
    else byRow.set(key, next);
  }
  if (changed) {
    invalidateSession(sessionId);
    tell();
  }
}

export function clearToolPreparingForRow(
  sessionId: string | undefined,
  rowId: string | undefined,
): void {
  if (!sessionId || byRow.size === 0) return;
  if (!rowId) {
    clearToolPreparingForSession(sessionId);
    return;
  }
  let changed = byRow.delete(keyOf(sessionId, rowId));
  changed = byRow.delete(keyOf(sessionId, "")) || changed;
  if (changed) {
    invalidateSession(sessionId);
    tell();
  }
}

export function clearToolPreparingForSession(sessionId: string | undefined): void {
  if (!sessionId || byRow.size === 0) return;
  const prefix = `${sessionId}\u0000`;
  let changed = false;
  for (const key of [...byRow.keys()]) {
    if (key.startsWith(prefix)) {
      byRow.delete(key);
      changed = true;
    }
  }
  if (changed) {
    invalidateSession(sessionId);
    tell();
  }
}

export function clearAllToolPreparing(): void {
  if (byRow.size === 0) return;
  byRow.clear();
  sessionCache.clear();
  tell();
}

/** Referentially stable aggregate of all live preparing entries for a session (across all rows). */
export function getSessionToolPreparing(
  sessionId: string | undefined,
): readonly ToolPreparingEntry[] {
  if (!sessionId || byRow.size === 0) return EMPTY;
  const cached = sessionCache.get(sessionId);
  if (cached !== undefined) return cached;
  const prefix = `${sessionId}\u0000`;
  let single: readonly ToolPreparingEntry[] | null = null;
  let merged: ToolPreparingEntry[] | null = null;
  let seen: Set<string> | null = null;
  for (const [key, list] of byRow) {
    if (!key.startsWith(prefix) || list.length === 0) continue;
    if (single === null && merged === null) {
      single = list;
      continue;
    }
    if (merged === null) {
      merged = [...single!];
      seen = new Set(merged.map((entry) => entry.tool_call_id));
      single = null;
    }
    for (const entry of list) {
      if (seen!.has(entry.tool_call_id)) {
        const idx = merged.findIndex((item) => item.tool_call_id === entry.tool_call_id);
        if (idx >= 0) merged[idx] = entry;
      } else {
        seen!.add(entry.tool_call_id);
        merged.push(entry);
      }
    }
  }
  const result: readonly ToolPreparingEntry[] = merged ?? single ?? EMPTY;
  if (result !== EMPTY) sessionCache.set(sessionId, result);
  return result;
}

export function getToolPreparing(
  sessionId: string | undefined,
  rowId: string | undefined,
  exact = false,
): readonly ToolPreparingEntry[] {
  if (!sessionId || byRow.size === 0) return EMPTY;
  if (exact) {
    if (!rowId) return EMPTY;
    const exactList = byRow.get(keyOf(sessionId, rowId));
    return exactList && exactList.length > 0 ? exactList : EMPTY;
  }
  if (!rowId) return getSessionToolPreparing(sessionId);
  const exactList = byRow.get(keyOf(sessionId, rowId));
  if (exactList && exactList.length > 0) return exactList;
  const fallback = byRow.get(keyOf(sessionId, ""));
  if (fallback && fallback.length > 0) return fallback;
  return EMPTY;
}

const subscribe = (listener: () => void) => {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
};

const never = () => () => {};

/** Subscribe only while an assistant reply is actively streaming. */
export function useToolPreparing(
  sessionId: string | undefined,
  rowId: string | undefined,
  active: boolean,
  exact = false,
): readonly ToolPreparingEntry[] {
  const enabled = active && Boolean(sessionId) && (!exact || Boolean(rowId));
  const read = () => (enabled ? getToolPreparing(sessionId, rowId, exact) : EMPTY);
  return useSyncExternalStore(enabled ? subscribe : never, read, () => EMPTY);
}

/** Subscribe to all preparing entries for a session only while active (sidebar, work chart). */
export function useSessionToolPreparing(
  sessionId: string | undefined,
  active: boolean,
): readonly ToolPreparingEntry[] {
  const read = () => (active && sessionId ? getSessionToolPreparing(sessionId) : EMPTY);
  return useSyncExternalStore(active && sessionId ? subscribe : never, read, () => EMPTY);
}

/** Exclude entries already reconciled into authoritative blocks (referentially stable when unchanged). */
export function filterUnreconciledPreparing(
  entries: readonly ToolPreparingEntry[],
  blocks: readonly { type?: string; tool_call_id?: string }[] | undefined,
): readonly ToolPreparingEntry[] {
  if (entries.length === 0) return EMPTY;
  if (!blocks || blocks.length === 0) return entries;
  let known: Set<string> | null = null;
  for (const block of blocks) {
    if (block.type === "tool" && block.tool_call_id) {
      (known ??= new Set()).add(block.tool_call_id);
    }
  }
  if (!known) return entries;
  let dropped = false;
  for (const entry of entries) {
    if (known.has(entry.tool_call_id)) {
      dropped = true;
      break;
    }
  }
  if (!dropped) return entries;
  const remaining = entries.filter((entry) => !known!.has(entry.tool_call_id));
  return remaining.length === 0 ? EMPTY : remaining;
}

