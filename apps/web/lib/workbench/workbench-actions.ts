/** HTTP helpers for project workbench CRUD and pinning from chat. */

import { jsonFetch } from "@/lib/net/fetch-client";
import type { ProjectWorkbench } from "@/lib/workbench/workbench-thumbnail";

export const WORKBENCH_LIST_CHANGED_EVENT = "op:workbench-list-changed";

export function notifyWorkbenchListChanged(projectId: string): void {
  if (typeof window === "undefined") return;
  window.dispatchEvent(new CustomEvent<string>(WORKBENCH_LIST_CHANGED_EVENT, { detail: projectId }));
}

export async function listProjectWorkbenches(projectId: string): Promise<{ items: ProjectWorkbench[]; truncated: boolean }> {
  const data = await jsonFetch(`/api/projects/${encodeURIComponent(projectId)}/workbenches`, { cache: "no-store" }) as {
    items?: ProjectWorkbench[];
    truncated?: boolean;
  };
  return {
    items: Array.isArray(data.items) ? data.items : [],
    truncated: Boolean(data.truncated),
  };
}

export async function renameWorkbenchFile(
  projectId: string,
  path: string,
  name: string,
): Promise<{ path: string; name: string }> {
  const data = await jsonFetch(`/api/projects/${encodeURIComponent(projectId)}/workbenches/rename`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ path, name }),
  }) as { path: string; name: string };
  notifyWorkbenchListChanged(projectId);
  return data;
}

export async function duplicateWorkbenchFile(
  projectId: string,
  path: string,
  name?: string,
): Promise<{ path: string; name: string }> {
  const data = await jsonFetch(`/api/projects/${encodeURIComponent(projectId)}/workbenches/duplicate`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ path, ...(name ? { name } : {}) }),
  }) as { path: string; name: string };
  notifyWorkbenchListChanged(projectId);
  return data;
}

export async function deleteWorkbenchFile(
  projectId: string,
  path: string,
): Promise<{ path: string; trash_entry_id?: string | null }> {
  const data = await jsonFetch(`/api/projects/${encodeURIComponent(projectId)}/workbenches/delete`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ path }),
  }) as { path: string; trash_entry_id?: string | null };
  notifyWorkbenchListChanged(projectId);
  return data;
}

export type PinWorkbenchPayload =
  | { kind: "text"; text: string; workbench_path?: string; create_new?: boolean; color?: string }
  | { kind: "file"; file: string; workbench_path?: string; create_new?: boolean; color?: string };

export async function pinToWorkbench(
  projectId: string,
  payload: PinWorkbenchPayload,
): Promise<{ path: string; node_id: string; created: boolean }> {
  const data = await jsonFetch(`/api/projects/${encodeURIComponent(projectId)}/workbenches/pin`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  }) as { path: string; node_id: string; created: boolean };
  notifyWorkbenchListChanged(projectId);
  return data;
}
