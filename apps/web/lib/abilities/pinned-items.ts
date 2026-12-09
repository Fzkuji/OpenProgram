import type { ApplicationRow } from "@/components/applications/application-rows";
import { useFunctions } from "@/lib/abilities/functions-store";
import { runtimeState } from "@/lib/runtime-bridge/state";
import type { AgenticFunction } from "@/lib/session-store";
import type { FunctionsMeta } from "@/lib/types";

export const APP_PIN_PREFIX = "app:";

const UPPERCASE_TOKENS = new Set([
  "ai",
  "api",
  "cli",
  "csv",
  "html",
  "json",
  "llm",
  "mcp",
  "pdf",
  "pr",
  "sql",
  "ui",
  "url",
  "xml",
]);

export type PinnedEntry =
  | {
      key: string;
      kind: "application";
      app: ApplicationRow;
      label: string;
      tip: string;
    }
  | {
      key: string;
      kind: "workflow";
      fn: AgenticFunction;
      label: string;
      tip: string;
    };

export function isAppPin(key: string): boolean {
  return key.startsWith(APP_PIN_PREFIX);
}

export function appPinKey(appId: string): string {
  return `${APP_PIN_PREFIX}${appId}`;
}

export function appIdFromPin(key: string): string | null {
  return isAppPin(key) ? key.slice(APP_PIN_PREFIX.length) : null;
}

export function hasPinnedApps(favorites: readonly string[] | undefined): boolean {
  return Boolean(favorites?.some(isAppPin));
}

/** Format snake_case / kebab-case workflow invocation names cleanly for display. */
export function formatWorkflowLabel(name: string): string {
  if (!name) return "";
  if (/[_-]/.test(name)) {
    const tokens = name.split(/[_-]+/).filter(Boolean);
    if (tokens.length === 0) return name;
    return tokens
      .map((token) => {
        const lower = token.toLowerCase();
        if (UPPERCASE_TOKENS.has(lower)) return lower.toUpperCase();
        return token.charAt(0).toUpperCase() + token.slice(1);
      })
      .join(" ");
  }
  if (UPPERCASE_TOKENS.has(name.toLowerCase())) return name.toUpperCase();
  if (name === name.toLowerCase()) {
    return name.charAt(0).toUpperCase() + name.slice(1);
  }
  return name;
}

/** Resolve ordered pin keys (`"app:<id>"` and workflow names) into unified entries. */
export function resolvePinnedEntries(
  order: readonly string[],
  availableFunctions: readonly AgenticFunction[],
  appRows: readonly ApplicationRow[],
): PinnedEntry[] {
  const fnByName = new Map(availableFunctions.map((fn) => [fn.name, fn] as const));
  const appById = new Map(appRows.map((row) => [row.id, row] as const));
  const seen = new Set<string>();
  const entries: PinnedEntry[] = [];

  for (const key of order) {
    if (!key || seen.has(key)) continue;
    seen.add(key);
    const appId = appIdFromPin(key);
    if (appId !== null) {
      const app = appById.get(appId);
      if (!app || !app.enabled || (!app.definition && !app.builtinTab)) continue;
      entries.push({
        key,
        kind: "application",
        app,
        label: app.title,
        tip: app.description || app.title,
      });
      continue;
    }

    const fn = fnByName.get(key);
    if (!fn) continue;
    const label = formatWorkflowLabel(fn.name);
    const desc = fn.description?.trim() || "";
    const tip = desc
      ? label !== fn.name
        ? `${fn.name} — ${desc}`
        : desc
      : fn.name;
    entries.push({
      key,
      kind: "workflow",
      fn,
      label,
      tip,
    });
  }

  return entries;
}

export function hasPinnedEntries(
  favorites: readonly string[] | undefined,
  availableFunctions: readonly AgenticFunction[],
  appRows: readonly ApplicationRow[],
): boolean {
  if (!favorites || favorites.length === 0) return false;
  return resolvePinnedEntries(favorites, availableFunctions, appRows).length > 0;
}

/**
 * Keep invisible/not-yet-loaded pinned keys intact when visible entries are
 * dragged into a new order.
 */
export function mergeReorderedKeys(
  visibleNextKeys: readonly string[],
  fullOrder: readonly string[],
): string[] {
  const seen = new Set(visibleNextKeys);
  const next = [...visibleNextKeys];
  for (const key of fullOrder) {
    if (!seen.has(key)) {
      seen.add(key);
      next.push(key);
    }
  }
  return next;
}

function cloneMeta(meta: Partial<FunctionsMeta> | null | undefined): FunctionsMeta {
  const folders = meta?.folders && typeof meta.folders === "object" ? meta.folders : {};
  const icons = meta?.icons && typeof meta.icons === "object" ? meta.icons : {};
  return {
    favorites: Array.isArray(meta?.favorites) ? [...meta.favorites] : [],
    folders: Object.fromEntries(
      Object.entries(folders).map(([folder, items]) => [
        folder,
        Array.isArray(items) ? [...items] : [],
      ]),
    ),
    icons: { ...icons },
  };
}

/** Store `meta` in both the reactive functions store and legacy runtimeState. */
export function setProgramsMetaCache(meta: Partial<FunctionsMeta> | null | undefined): FunctionsMeta {
  const fresh = cloneMeta(meta);
  useFunctions.getState().setMeta(fresh);
  runtimeState.programsMeta = { ...fresh };
  return fresh;
}

/**
 * Publish updated programs/pinned meta to the React store and runtimeState
 * immediately, then persist via POST /api/programs/meta.
 */
export async function persistProgramsMeta(meta: Partial<FunctionsMeta>): Promise<void> {
  const fresh = setProgramsMetaCache(meta);
  try {
    await fetch("/api/programs/meta", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(fresh),
    });
  } catch (err) {
    console.error("Save programs/meta failed:", err);
  }
}

export async function togglePinnedKey(key: string): Promise<boolean> {
  const current = cloneMeta(useFunctions.getState().meta);
  const exists = current.favorites.includes(key);
  const favorites = exists
    ? current.favorites.filter((item) => item !== key)
    : [...current.favorites, key];
  await persistProgramsMeta({ ...current, favorites });
  return !exists;
}

export async function unpinKey(key: string): Promise<void> {
  const current = cloneMeta(useFunctions.getState().meta);
  if (!current.favorites.includes(key)) return;
  await persistProgramsMeta({
    ...current,
    favorites: current.favorites.filter((item) => item !== key),
  });
}
