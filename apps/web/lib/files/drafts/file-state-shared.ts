/** Identity of project files, and the notice about their drafts. */

export interface Project {
  id: string;
  name: string;
  path: string;
  is_default: boolean;
  /** The machine its folder is on; absent or "local" for this computer. */
  machine_id?: string | null;
}

const FILE_OWNER_KEYS = [
  "project_id", "session_id", "assistant_msg_id", "path", "snapshot_id",
] as const;

export function fileResponseMatchesOwner(
  data: Record<string, unknown>,
  payload: Record<string, unknown>,
): boolean {
  const staleOrError = data.status === "stale"
    || data.status === "error"
    || typeof data.error_code === "string";
  return FILE_OWNER_KEYS.every((key) => {
    if (payload[key] === undefined) return true;
    if (key === "snapshot_id" && staleOrError && data[key] == null) return true;
    return data[key] === payload[key];
  });
}

/** Tell the person what became of unsaved changes, where the action itself shows nothing. */
export function reportDraftPersistenceError(message: string): void {
  if (typeof window !== "undefined") window.dispatchEvent(new CustomEvent("project-draft-error", { detail: { message } }));
}

export function fileScopeKey(projectId: string, path: string): string {
  return `${projectId}:${path}`;
}

export type FileReadResult = {
  project_id: string;
  path: string;
  content?: string;
  size: number;
  mtime: number;
  revision?: string;
  truncated?: boolean;
  binary?: boolean;
  too_large?: boolean;
  error?: string;
};
