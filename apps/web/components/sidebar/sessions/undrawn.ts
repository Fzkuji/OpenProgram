import type { ConvSummary } from "@/lib/session-store/types";

/**
 * What the list's empty boxes stand for (list-window.ts). A drag reads the
 * places of all rows and projects from the document: where it meets a box
 * (`data-undrawn`), it reads the places of what is behind it here.
 */
export interface UndrawnProject { id: string; height: number; header: number; row: number; rows: readonly ConvSummary[] }
export type Undrawn = { rows: readonly ConvSummary[] } | { projects: readonly UndrawnProject[] };

const behind = new WeakMap<Element, Undrawn>();

/** Says what `box` stands for, top to bottom, 1px apart. */
export function standsFor(box: Element | null, what: Undrawn): void {
  if (box) behind.set(box, what);
}

export interface RowPlace { id: string; top: number; bottom: number }
export interface ProjectPlace { id: string; left: number; right: number; top: number; height: number; header: number; rows: RowPlace[] }

/** Whether the projects stand side by side (a wide sidebar), not in one stack. */
export const inColumns = (places: readonly { left: number }[]): boolean =>
  places.some(({ left }) => Math.abs(left - places[0].left) > 40);

function rowPlaces(rows: readonly ConvSummary[], top: number, height: number): RowPlace[] {
  return rows.map((row, index) => ({
    id: row.id, top: top + index * (height + 1), bottom: top + index * (height + 1) + height,
  }));
}

/** The projects of the list under `root` in document order, drawn or not,
 *  with the places of their headers and rows. */
export function projectPlaces(root: Element): ProjectPlace[] {
  const places: ProjectPlace[] = [];
  for (const element of Array.from(root.querySelectorAll<HTMLElement>("[data-project-id], [data-undrawn='projects']"))) {
    const bounds = element.getBoundingClientRect();
    if (element.dataset.projectId === undefined) {
      const box = behind.get(element);
      let { top } = bounds;
      for (const project of box && "projects" in box ? box.projects : []) {
        places.push({ id: project.id, left: bounds.left, right: bounds.right, top, height: project.height, header: project.header,
          rows: rowPlaces(project.rows, top + project.header + 1, project.row) });
        top += project.height + 1;
      }
      continue;
    }
    const rows: RowPlace[] = [];
    for (const row of Array.from(element.querySelectorAll<HTMLElement>("[data-chat-row], [data-undrawn='rows']"))) {
      const rect = row.getBoundingClientRect();
      const box = behind.get(row);
      if (box && "rows" in box) rows.push(...rowPlaces(box.rows, rect.top, (rect.height + 1) / box.rows.length - 1));
      else rows.push({ id: row.dataset.chatRow!, top: rect.top, bottom: rect.top + rect.height });
    }
    const header = element.querySelector<HTMLElement>("[data-project-header]")?.getBoundingClientRect();
    places.push({ id: element.dataset.projectId, left: bounds.left, right: bounds.right, top: bounds.top, height: bounds.height, header: header?.height ?? 0, rows });
  }
  return places;
}
