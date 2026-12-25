// What a person typed in the pull request window and has not sent, by where
// it belongs. It survives closing the window, loading the page again and a
// restart; what is older than a month is dropped.
import { useCallback, useState } from "react";

import type { LineComment } from "@/lib/git/pull-requests";
import { readLocal, removeLocal, writeLocal } from "@/lib/storage/local-storage";

const STORAGE_KEY = "openprogram.pullRequestTexts";
const MAX_ENTRIES = 60;
const MAX_AGE_MS = 30 * 24 * 3600 * 1000;
const WRITE_PAUSE_MS = 300;

interface Entry { at: number; value: unknown }

function stored(): Record<string, Entry> {
  try {
    const found: unknown = JSON.parse(readLocal(STORAGE_KEY) ?? "{}");
    return found && typeof found === "object" && !Array.isArray(found) ? found as Record<string, Entry> : {};
  } catch {
    return {};
  }
}

let kept: Map<string, Entry> | null = null;
/** Keys to write; what another window wrote meanwhile stays. */
const changed = new Set<string>();
let timer: ReturnType<typeof setTimeout> | null = null;

function entries(): Map<string, Entry> {
  if (!kept) {
    kept = new Map(Object.entries(stored()).filter(([, entry]) => Date.now() - Number(entry?.at) < MAX_AGE_MS));
    if (typeof window !== "undefined") window.addEventListener("pagehide", write);
  }
  return kept;
}

function write(): void {
  if (timer) clearTimeout(timer);
  timer = null;
  if (!changed.size) return;
  const all = stored();
  for (const key of changed) {
    const entry = entries().get(key);
    if (entry) all[key] = entry;
    else delete all[key];
  }
  changed.clear();
  const newest = Object.entries(all).filter(([, entry]) => Date.now() - Number(entry?.at) < MAX_AGE_MS)
    .sort(([, a], [, b]) => b.at - a.at).slice(0, MAX_ENTRIES);
  if (newest.length) writeLocal(STORAGE_KEY, JSON.stringify(Object.fromEntries(newest)));
  else removeLocal(STORAGE_KEY);
}

function read<T>(key: string): T | undefined {
  return entries().get(key)?.value as T | undefined;
}

function keep(key: string, value: unknown): void {
  if (value === undefined) entries().delete(key);
  else entries().set(key, { at: Date.now(), value });
  changed.add(key);
  timer ??= setTimeout(write, WRITE_PAUSE_MS);
}

/** A text state that starts with what was typed at `key` before. An empty
 *  text is not kept. */
export function useKeptText(key: string): [string, (value: string) => void] {
  const [value, setValue] = useState(() => read<string>(key) ?? "");
  const change = useCallback((next: string) => {
    keep(key, next || undefined);
    setValue(next);
  }, [key]);
  return [value, change];
}

/** The comments on lines that go with the next review of a pull request. */
export function useKeptLines(url: string): [LineComment[], (change: (lines: LineComment[]) => LineComment[]) => void] {
  const key = `${url}#lines`;
  const [lines, setLines] = useState(() => read<LineComment[]>(key) ?? []);
  const change = useCallback((next: (lines: LineComment[]) => LineComment[]) => {
    const now = next(read<LineComment[]>(key) ?? []);
    keep(key, now.length ? now : undefined);
    setLines(now);
  }, [key]);
  return [lines, change];
}

export interface KeptDraft {
  title: string;
  body: string;
  base: string | null;
  draft: boolean;
}

/** The unsent form of a new pull request, by machine, folder and branch. */
export const keptDrafts = {
  get: (key: string) => read<KeptDraft>(`new:${key}`),
  set: (key: string, draft: KeptDraft) => keep(`new:${key}`, draft),
  forget: (key: string) => keep(`new:${key}`, undefined),
};

/** A changed title and text that are not saved, with what they were before. */
export interface KeptEdit {
  title: string;
  body: string;
  before: { title: string; body: string };
}

export const keptEdits = {
  get: (url: string) => read<KeptEdit>(`${url}#edit`),
  set: (url: string, edit: KeptEdit) => keep(`${url}#edit`, edit),
  forget: (url: string) => keep(`${url}#edit`, undefined),
};
