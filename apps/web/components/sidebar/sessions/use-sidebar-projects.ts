"use client";

import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { writeLocal } from "@/lib/storage/local-storage";
import { useSessionStore } from "@/lib/session-store";
import { listSessionProjects } from "@/lib/projects/list-projects";
import type { SidebarProject } from "./project-group";

const COLLAPSED_PROJECTS_KEY = "sidebar_collapsed_projects";

function readCollapsedProjects(): Set<string> {
  try {
    const raw = localStorage.getItem(COLLAPSED_PROJECTS_KEY);
    return new Set(raw ? (JSON.parse(raw) as string[]) : []);
  } catch {
    return new Set();
  }
}

/** The last project list the server sent. The list unmounts with the
 *  collapsed sidebar and mounts again when it opens; starting from this, a
 *  reply that brings nothing new changes nothing, so the list does not
 *  render again (and restyle every row) while the sidebar is still sliding
 *  open. */
let lastProjects: SidebarProject[] = [];
let lastProjectsLoaded = false;

function sameIdList(a: readonly string[] = [], b: readonly string[] = []): boolean {
  return a === b || (a.length === b.length && a.every((id, index) => id === b[index]));
}
/** The projects the server has, or null when it did not answer. The shared
 *  read: a new conversation's set change, or a reader in the page asking for
 *  the same list, reuses the answer the page already has; `project-changed`
 *  (every binding change) drops it first. */
async function readProjects(): Promise<SidebarProject[] | null> {
  const data = await listSessionProjects<{ projects: SidebarProject[]; session_id?: string | null }>("");
  return data?.projects ?? null;
}

/** What the sidebar shows of a project, beside its chats. */
const PROJECT_FIELDS = ["id", "name", "path", "is_default", "machine_id", "machine_name", "session_count", "unarchived_session_count",
  "hidden", "icon", "logo_url", "logo_version", "status"] as const satisfies readonly (keyof SidebarProject)[];
function sameProjects(a: SidebarProject[], b: SidebarProject[]): boolean {
  return a === b || (a.length === b.length && a.every((x, index) => {
    const y = b[index];
    return PROJECT_FIELDS.every((field) => x[field] === y[field]) && sameIdList(x.session_ids, y.session_ids);
  }));
}

/** The registry's projects as the sidebar lists them, and which are folded. */
export function useSidebarProjects(projectMode: boolean) {
  const [projects, setProjects] = useState<SidebarProject[]>(() => lastProjects);
  const [projectsLoaded, setProjectsLoaded] = useState<boolean>(() => lastProjectsLoaded);
  const projectModeRef = useRef(projectMode);
  useLayoutEffect(() => { projectModeRef.current = projectMode; });
  const showProjects = useCallback((next: SidebarProject[] | null): boolean => {
    if (!next) return false;
    const changed = !sameProjects(lastProjects, next);
    lastProjectsLoaded = true;
    // Even an updater that returns the same list renders the list once.
    if (changed) {
      lastProjects = next;
      setProjects(next);
    }
    if (changed || projectModeRef.current) setProjectsLoaded(true);
    return true;
  }, []);
  const refreshProjects = useCallback(() => readProjects().then(showProjects), [showProjects]);

  // The registry supplies both project grouping and stable-ID filtering. It
  // is read again when the session SET changes (create / delete).
  const membershipVersion = useSessionStore((s) => s.membershipVersion);
  const projectsAnswered = useRef(false);
  const socketOpen = useSessionStore((s) => s.wsStatus === "open");
  useEffect(() => {
    let cancelled = false;
    refreshProjects().then((ok) => { if (!cancelled) projectsAnswered.current = ok; });
    const onChanged = () => void refreshProjects();
    window.addEventListener("project-changed", onChanged);
    return () => {
      cancelled = true;
      window.removeEventListener("project-changed", onChanged);
    };
  }, [projectMode, membershipVersion, refreshProjects]);
  useEffect(() => {
    if (!socketOpen || projectsAnswered.current) return;
    let cancelled = false;
    refreshProjects().then((ok) => { if (!cancelled) projectsAnswered.current = ok; });
    return () => { cancelled = true; };
  }, [socketOpen, refreshProjects]);

  // Per-project collapse state, persisted per browser. The shell renders
  // only in the browser, so the first render already has it.
  const [collapsed, setCollapsed] = useState<ReadonlySet<string>>(readCollapsedProjects);
  const collapse = useCallback((next: ReadonlySet<string>) => {
    writeLocal(COLLAPSED_PROJECTS_KEY, JSON.stringify(Array.from(next)));
    setCollapsed(next);
  }, []);

  return { projects, setProjects, projectsLoaded, refreshProjects, collapsed, collapse };
}
