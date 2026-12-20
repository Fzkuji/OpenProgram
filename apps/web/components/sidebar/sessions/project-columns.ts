import { ProjectColumns } from "@/lib/projects/project-columns";
import { readLocal, writeLocal } from "@/lib/storage/local-storage";

const KEY = "openprogram.sidebar-project-columns";
let store: ProjectColumns | null = null;
/** The sidebar's own, read when a list is first laid out in columns. */
export const projectColumns = (): ProjectColumns => store ??= new ProjectColumns(readLocal(KEY));
export function keepProjectColumns(): void {
  const value = store?.toStore();
  if (value) writeLocal(KEY, value);
}
