/**
 * Shared file-browsing plumbing used by the right-sidebar FileTree,
 * the center FileTabPane / FileViewer, and anything else that talks
 * to the worker's project-file actions. (Was part of the v1
 * files-panel store; the tab state moved to center-tabs-store.)
 */
import { useCallback, useEffect, useSyncExternalStore } from "react";

import { listSessionProjects, peekSessionProjects, subscribeSessionProjects } from "@/lib/projects/list-projects";
import { onReconnected } from "@/lib/net/ws/changes";
import { useSessionStore } from "@/lib/session-store";
import type { Project } from "./drafts/file-state-shared";

export { fileResponseMatchesOwner } from "./drafts/file-state-shared";
export type { FileReadResult, Project } from "./drafts/file-state-shared";

interface ProjectListResponse {
  projects: Project[] | null;
  current_project_id: string | null;
  session_id: string | null;
  status?: "ready" | "error";
  error_code?: string | null;
  error?: string | null;
}

/** Resolve one captured owner through the shared listing. A failed read
 * is different from a successful read of a conversation without a folder. */
export async function readCurrentProject(
  sessionId: string | null, pendingProjectId: string | null,
): Promise<Project | null | undefined> {
  const data = await listSessionProjects<ProjectListResponse>(sessionId);
  return selectProject(data, sessionId, pendingProjectId);
}

function selectProject(
  data: ProjectListResponse | null, sessionId: string | null, pendingProjectId: string | null,
): Project | null | undefined {
  if (!data || data.status === "error" || !Array.isArray(data.projects)) return undefined;
  const wantId = (!sessionId ? pendingProjectId : null) ?? data.current_project_id;
  const cur = data.projects.find((p) => p.id === wantId) ?? data.projects.find((p) => p.is_default);
  // The default ad-hoc project may have no real folder.
  return cur?.path ? cur : null;
}

/**
 * Resolve the conversation's current project (id + path). Returns
 * undefined while resolving, null when nothing browsable is bound.
 *
 * The shared project list refreshes mounted readers after invalidation.
 * A new draft selection can retry an unanswered lookup.
 */
export function useCurrentProject(scope?: { sessionId: string | null; chatKey: string | null }): Project | null | undefined {
  const sessionId = useSessionStore((s) => scope ? scope.sessionId : s.currentSessionId);
  const pendingProjectId = useSessionStore((s) =>
    (scope ? scope.chatKey : s.activeChatKey)
      ? s.pendingProjectsByChat[(scope ? scope.chatKey : s.activeChatKey)!] ?? null : null,
  );
  const subscribe = useCallback(
    (notify: () => void) => subscribeSessionProjects(sessionId, notify, "fresh"), [sessionId],
  );
  const current = () => selectProject(
    peekSessionProjects<ProjectListResponse>(sessionId, "fresh"), sessionId, pendingProjectId,
  );
  useEffect(() => {
    const refresh = () => { void listSessionProjects(sessionId); };
    refresh();
    return onReconnected(refresh);
  }, [sessionId, pendingProjectId]);

  return useSyncExternalStore(subscribe, current, () => undefined);
}

/** URL of the worker's raw-bytes endpoint (same origin — single port). */
export function rawFileUrl(projectId: string, path: string): string {
  return `/files/raw?project_id=${encodeURIComponent(projectId)}&path=${encodeURIComponent(path)}`;
}

/** Raw bytes of an ABSOLUTE path — chat attachments, which live in the
 *  session workdir or a channel's inbound directory rather than under a
 *  project id. `/files/raw` refuses absolute paths on purpose; this is
 *  the separate route (`/api/file-raw`) that accepts one and checks it
 *  against the attachment roots. */
export function absRawFileUrl(absPath: string, sessionId?: string): string {
  const sid = sessionId ? `&session_id=${encodeURIComponent(sessionId)}` : "";
  return `/api/file-raw?path=${encodeURIComponent(absPath)}${sid}`;
}

/** Text of an ABSOLUTE path, same root check as {@link absRawFileUrl}. */
export function absFileReadUrl(absPath: string, sessionId?: string): string {
  const sid = sessionId ? `&session_id=${encodeURIComponent(sessionId)}` : "";
  return `/api/file-read?path=${encodeURIComponent(absPath)}${sid}`;
}
