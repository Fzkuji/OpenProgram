// Like Finder's list, rows sit 6px in from both panel edges (their hover and
// selection fills too) and keep 6px inside, so the first icon and the last
// column's text are both 12px from the edge.
export const fileColumnWidths = { size: 100, modified: 200, kind: 140, padding: 6, inset: 6 } as const;

export const fileColumnGrid = "var(--op-files-name-width, 220px) var(--op-files-size-width, 100px) 200px 140px";
export const nameAndSizeGrid = "var(--op-files-name-width, 220px) var(--op-files-size-width, 100px)";

// Below 720px only Name and Size fit, so the row ends after Size (Codex's
// tree likewise keeps every row inside the panel; nothing scrolls sideways).
export const fileColumnsWidth = "calc(var(--op-files-name-width, 220px) + var(--op-files-meta-width, 448px))";

export interface FileColumnLayout {
  all: boolean;
  nameWidth: number;
  sizeWidth: number;
  metaWidth: number;
}

/** Compute Name / Size / metadata column widths for a given scroll viewport
 *  width so `nameWidth + metaWidth + 2 * inset` never exceeds `width` — even
 *  at the right sidebar's 240px minWidth (where `scroll.clientWidth` is ~224px). */
export function computeFileColumnLayout(width: number, bare: boolean): FileColumnLayout {
  const rows = Math.max(0, width - 2 * fileColumnWidths.inset);
  if (bare) {
    return { all: false, nameWidth: rows, sizeWidth: 0, metaWidth: 0 };
  }
  const all = width >= 720;
  const sizeWidth = all
    ? fileColumnWidths.size
    : Math.min(fileColumnWidths.size, Math.max(72, rows - 120 - fileColumnWidths.padding));
  const metaWidth = sizeWidth + fileColumnWidths.padding + (all ? fileColumnWidths.modified + fileColumnWidths.kind : 0);
  const nameWidth = all ? Math.max(120, rows - metaWidth) : Math.max(48, rows - metaWidth);
  return { all, nameWidth, sizeWidth, metaWidth };
}
