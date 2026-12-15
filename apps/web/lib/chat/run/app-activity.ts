/**
 * Conversations being answered in their own app right now: the Claude app,
 * `claude` in a terminal, Codex. The server follows those apps' files
 * (state/store/session/external_import/live.py) and tells every client
 * what each such conversation is doing in an `app_activity` frame; the
 * session list carries the same on each row (`app_activity`), so a client
 * that connects mid-turn knows it at once. Their rows show running, as a
 * turn of OpenProgram's own does; the transcript shows the turn itself as
 * it is written, with the usual Thinking… and running tool rows.
 */
import { create } from "zustand";

export interface AppBackgroundTask {
  id: string;
  kind: "timer" | "command";
  label: string;
  started_at?: number;
  ends_at?: number;
  duration_s?: number;
}

export interface AppActivity {
  /** `thinking` while the model works, `tool` while a tool runs, `waiting` while waiting on background tasks/timers. */
  state: "thinking" | "tool" | "waiting";
  tool?: string;
  since?: number;
  /** The app answering: `Claude`, `Codex`, `Antigravity`. */
  app?: string;
  /** Background commands and timers the app is waiting on. */
  tasks?: AppBackgroundTask[];
}

interface AppActivityStore {
  bySession: Record<string, AppActivity>;
  set: (sessionId: string, activity: AppActivity | null) => void;
  /** The session list's rows, each with what it is doing now. */
  seed: (rows: readonly { id?: unknown; app_activity?: unknown }[]) => void;
  /** Merge a subsequent page or project slice without dropping existing entries. */
  merge: (rows: readonly { id?: unknown; app_activity?: unknown }[]) => void;
}

function activityOf(value: unknown): AppActivity | null {
  if (!value || typeof value !== "object") return null;
  const state = (value as { state?: unknown }).state;
  return state === "thinking" || state === "tool" || state === "waiting" ? (value as AppActivity) : null;
}

export const useAppActivity = create<AppActivityStore>((set) => ({
  bySession: {},
  set: (sessionId, activity) => set((s) => {
    const next = { ...s.bySession };
    const now = activityOf(activity);
    if (now) next[sessionId] = now;
    else if (sessionId in next) delete next[sessionId];
    else return s;
    return { bySession: next };
  }),
  seed: (rows) => set(() => {
    const next: Record<string, AppActivity> = {};
    for (const row of rows) {
      const activity = activityOf(row.app_activity);
      if (typeof row.id === "string" && activity) next[row.id] = activity;
    }
    return { bySession: next };
  }),
  merge: (rows) => set((s) => {
    let next: Record<string, AppActivity> | null = null;
    for (const row of rows) {
      if (typeof row.id !== "string") continue;
      const activity = activityOf(row.app_activity);
      if (activity) {
        next ??= { ...s.bySession };
        next[row.id] = activity;
      } else if (row.id in (next ?? s.bySession)) {
        next ??= { ...s.bySession };
        delete next[row.id];
      }
    }
    return next ? { bySession: next } : s;
  }),
}));

/** The `app_activity` frame: one conversation's activity, or its end. */
export function handleAppActivity(data: unknown): void {
  const sessionId = (data as { session_id?: unknown } | null)?.session_id;
  if (typeof sessionId !== "string" || !sessionId) return;
  useAppActivity.getState().set(sessionId, activityOf((data as { activity?: unknown }).activity));
}
