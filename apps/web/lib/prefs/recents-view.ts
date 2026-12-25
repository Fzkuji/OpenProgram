import type { ProjectSort } from "../projects/project-groups";
/**
 * recents-view — per-browser view preferences for the sidebar Recents
 * list (which Status to show, how to sort, whether to group).
 *
 * These are *view* preferences, not conversation data — they describe
 * how THIS browser displays the list, so they live in localStorage,
 * not on the server. (The conversation flags they act on — pinned /
 * archived / group — are server data in meta.json.)
 *
 * Same localStorage + ``useSyncExternalStore`` shape as
 * ``lib/prefs/user-profile.ts``: a cached snapshot (stable object identity so
 * React doesn't loop), a change event, and a hook.
 */

export type RecentsStatus = "active" | "archived" | "all";
/** How the list is sectioned (UI labels in parens):
 *  - none    → date buckets — "Date" (the default)
 *  - state   → Working (a task is running) / Completed — "State"
 *  - project → by the conversation's project path (backend-fed) — "Project"
 *  - flat    → one flat run, no headers — "None"
 *  ("none" keeps its value for back-compat with saved prefs; its label is
 *  "Date". "flat" is the true no-grouping option, shown last.) */
export type RecentsGroupBy = "none" | "state" | "project" | "flat";
/** Order of rows: recency (last activity), created (creation time),
 *  title (alphabetical). recency/created both key off created_at until
 *  the backend tracks a separate last-activity timestamp. */
export type RecentsSort = "recency" | "created" | "title";
/** Time window on the conversation's last activity (created_at /
 *  updated_at). "all" = no window. */
export type RecentsActivity = "all" | "1d" | "7d" | "30d";
/** Origin filter replacing the legacy empty Environment placeholder. */
export type RecentsSource = "all" | "openprogram" | "external" | "channel";

export type RecentsShow = "all" | "running" | "attention" | "unread";

export interface RecentsView {
  projectOrder: string[];
  projectSort: ProjectSort;
  pinnedProjects: string[];
  /** The default project (where a chat with no project is saved) is
   *  pinned until the person unpins it, so the list shows from the start
   *  where such chats go. */
  defaultUnpinned: boolean;
  /** Pinned computers: each stands whole in the Pinned list. */
  pinnedMachines: string[];
  projectSectionNames: string[];
  projectSections: Record<string, string>;
  sortDirection: "asc" | "desc";
  status: RecentsStatus;
  /** Project filter. ``"all"`` = no filter. Stored as a project id /
   *  name; the backend that introduces projects fills the option list
   *  + applies the filter — the UI is wired and ready. */
  project: string;
  /** Legacy field kept for storage back-compat; UI uses `source`. */
  environment: string;
  source: RecentsSource;
  lastActivity: RecentsActivity;
  groupBy: RecentsGroupBy;
  sort: RecentsSort;
  /** Persisted collapsed keys for recent/state/project sections. */
  collapsedGroups: string[];
  /** Older (>7d) date bucket keys explicitly opened by the user. */
  openedOldBuckets: string[];
  /** Only the conversations that run, that need the user, or that have a
   *  result not looked at; each is one of these at most. It holds for
   *  this visit: a list found short after a restart would look like lost chats. */
  show: RecentsShow;
  /** What a project's card holds in a wide sidebar: its first chats, or a
   *  square for each of them. */
  density: "list" | "squares";
}

export const DEFAULT_RECENTS_VIEW: RecentsView = {
  projectOrder: [],
  projectSort: "recency",
  pinnedProjects: [],
  defaultUnpinned: false,
  pinnedMachines: [],
  projectSectionNames: [],
  projectSections: {},
  sortDirection: "desc",
  status: "active",
  project: "all",
  environment: "all",
  source: "all",
  lastActivity: "all",
  groupBy: "none",
  sort: "recency",
  collapsedGroups: [],
  openedOldBuckets: [],
  show: "all",
  density: "list",
};

const STORAGE_KEY = "recents_view";
const CHANGE_EVT = "recents-view-change";

let _cached: RecentsView | null = null;

function _read(): RecentsView {
  if (typeof window === "undefined") return DEFAULT_RECENTS_VIEW;
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    if (!raw) return DEFAULT_RECENTS_VIEW;
    const p = JSON.parse(raw) as Partial<RecentsView>;
    return {
      projectOrder: Array.isArray(p.projectOrder) && p.projectOrder.every((id) => typeof id === "string") ? [...new Set(p.projectOrder)] : [],
      projectSort: ["recency", "oldest", "name", "manual"].includes(p.projectSort ?? "") ? p.projectSort! : (Array.isArray(p.projectOrder) && p.projectOrder.length ? "manual" : "recency"),
      pinnedProjects: Array.isArray(p.pinnedProjects) ? [...new Set(p.pinnedProjects.filter((id) => typeof id === "string"))] : [],
      defaultUnpinned: p.defaultUnpinned === true,
      pinnedMachines: Array.isArray(p.pinnedMachines) ? [...new Set(p.pinnedMachines.filter((id) => typeof id === "string"))] : [],
      projectSectionNames: Array.isArray(p.projectSectionNames) ? [...new Set(p.projectSectionNames.filter((name) => typeof name === "string" && name.trim() && name !== "__pinned__"))] : [],
      projectSections: p.projectSections && typeof p.projectSections === "object" && !Array.isArray(p.projectSections) ? Object.fromEntries(Object.entries(p.projectSections).filter(([, value]) => typeof value === "string")) : {},
      sortDirection: p.sortDirection === "asc" || p.sortDirection === "desc" ? p.sortDirection : p.sort === "title" ? "asc" : "desc",
      status: p.status || DEFAULT_RECENTS_VIEW.status,
      project: p.project || DEFAULT_RECENTS_VIEW.project,
      environment: p.environment || DEFAULT_RECENTS_VIEW.environment,
      source: (["all", "openprogram", "external", "channel"].includes(p.source ?? "") ? p.source! : DEFAULT_RECENTS_VIEW.source),
      lastActivity: p.lastActivity || DEFAULT_RECENTS_VIEW.lastActivity,
      groupBy: p.groupBy || DEFAULT_RECENTS_VIEW.groupBy,
      sort: p.sort || DEFAULT_RECENTS_VIEW.sort,
      collapsedGroups: Array.isArray(p.collapsedGroups) ? [...new Set(p.collapsedGroups.filter((k) => typeof k === "string"))] : [],
      openedOldBuckets: Array.isArray(p.openedOldBuckets) ? [...new Set(p.openedOldBuckets.filter((k) => typeof k === "string"))] : [],
      show: DEFAULT_RECENTS_VIEW.show,
      density: p.density === "squares" ? "squares" : "list",
    };
  } catch {
    return DEFAULT_RECENTS_VIEW;
  }
}

/** The pinned projects' ids, the default project's among them unless it
 *  was unpinned. */
export function pinnedProjectIds(view: RecentsView, defaultId: string | null | undefined): string[] {
  const ids = view.pinnedProjects.filter((id) => id !== defaultId);
  return defaultId && !view.defaultUnpinned ? [defaultId, ...ids] : ids;
}

/** Pins or unpins a project; the default project's choice is kept apart. */
export function setProjectPinned(id: string, pinned: boolean, isDefault: boolean): void {
  const view = getRecentsView();
  const rest = view.pinnedProjects.filter((other) => other !== id);
  setRecentsView(isDefault
    ? { pinnedProjects: rest, defaultUnpinned: !pinned }
    : { pinnedProjects: pinned ? [...rest, id] : rest });
}

export function setMachinePinned(id: string, pinned: boolean): void {
  const rest = getRecentsView().pinnedMachines.filter((other) => other !== id);
  setRecentsView({ pinnedMachines: pinned ? [...rest, id] : rest });
}

/** Two entries of one computer became one: what this browser keeps under
 *  the earlier id (a machine's, or a project's `@<machine>/<project>`)
 *  goes on under the id it has now. */
export function renameMachines(now: ReadonlyMap<string, string>): void {
  if (!now.size) return;
  const machine = (id: string) => now.get(id) ?? id;
  const project = (id: string) => id.replace(/^@([^/]+)(?=\/)/, (_, earlier: string) => `@${machine(earlier)}`);
  const view = getRecentsView();
  const each = (ids: string[], name: (id: string) => string) => [...new Set(ids.map(name))];
  const next = {
    projectOrder: each(view.projectOrder, project),
    pinnedProjects: each(view.pinnedProjects, project),
    pinnedMachines: each(view.pinnedMachines, machine),
    projectSections: Object.fromEntries(Object.entries(view.projectSections).map(([id, section]) => [project(id), section])),
    project: project(view.project),
  };
  if (Object.entries(next).some(([key, value]) => JSON.stringify(value) !== JSON.stringify(view[key as keyof RecentsView]))) {
    setRecentsView(next);
  }
}

export function getRecentsView(): RecentsView {
  if (_cached === null) _cached = _read();
  return _cached;
}

/** Merge a partial update into the stored view + notify subscribers. */
export function setRecentsView(patch: Partial<RecentsView>): void {
  if (typeof window === "undefined") return;
  _cached = { ...getRecentsView(), ...patch };
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(_cached));
  } finally {
    window.dispatchEvent(new Event(CHANGE_EVT));
  }
}

/** ⌘⌥U: only the conversations with a result not looked at, and all of them again. */
export function toggleUnread(): void {
  setRecentsView({ show: getRecentsView().show === "unread" ? "all" : "unread" });
}

export function subscribeRecentsView(fn: () => void): () => void {
  if (typeof window === "undefined") return () => {};
  const onChange = () => fn();
  const onStorage = (e: StorageEvent) => {
    if (e.key === STORAGE_KEY) {
      _cached = null;
      fn();
    }
  };
  window.addEventListener(CHANGE_EVT, onChange);
  window.addEventListener("storage", onStorage);
  return () => {
    window.removeEventListener(CHANGE_EVT, onChange);
    window.removeEventListener("storage", onStorage);
  };
}

import { useSyncExternalStore } from "react";

/** Re-renders whenever the Recents view prefs change. */
export function useRecentsView(): RecentsView {
  return useSyncExternalStore(
    subscribeRecentsView,
    getRecentsView,
    () => DEFAULT_RECENTS_VIEW,
  );
}
