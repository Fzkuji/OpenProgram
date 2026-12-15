/** Rows dragged out of a project's file tree carry which project they come
 *  from and their paths, so a drop target elsewhere in the window (a
 *  workbench) can place them; the tree's own library only writes a bare
 *  path as text. */

export const PROJECT_PATHS_TYPE = "application/x-openprogram-project-paths";

export interface DraggedProjectPaths {
  projectId: string;
  items: { path: string; type: "file" | "dir" }[];
}

export function carriesProjectPaths(data: Pick<DataTransfer, "types"> | null | undefined): boolean {
  return Boolean(data && Array.from(data.types ?? []).includes(PROJECT_PATHS_TYPE));
}

export function writeProjectPaths(data: Pick<DataTransfer, "setData">, dragged: DraggedProjectPaths): void {
  data.setData(PROJECT_PATHS_TYPE, JSON.stringify(dragged));
}

export function readProjectPaths(data: Pick<DataTransfer, "getData">): DraggedProjectPaths | null {
  let parsed: unknown;
  try { parsed = JSON.parse(data.getData(PROJECT_PATHS_TYPE) || "null"); } catch { return null; }
  if (!parsed || typeof parsed !== "object") return null;
  const { projectId, items } = parsed as { projectId?: unknown; items?: unknown };
  if (typeof projectId !== "string" || !projectId || !Array.isArray(items)) return null;
  const clean = items.flatMap((item) => {
    if (!item || typeof item !== "object") return [];
    const { path, type } = item as { path?: unknown; type?: unknown };
    if (typeof path !== "string" || !path || path.startsWith("/") || path.split("/").includes("..")) return [];
    return [{ path, type: type === "dir" ? "dir" as const : "file" as const }];
  });
  return clean.length ? { projectId, items: clean } : null;
}

/** What a drag from the tree moves: every selected row when the dragged
 *  row is one of them, else that row alone. */
export function draggedRows(dragged: string, selected: readonly string[]): string[] {
  return selected.includes(dragged) ? [...selected] : [dragged];
}
