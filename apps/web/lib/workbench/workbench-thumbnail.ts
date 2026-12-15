/** History draws each workbench as a small map of its cards. */

export interface ProjectWorkbench {
  path: string;
  name: string;
  size: number;
  mtime: number;
  cards: number;
  kinds: Record<string, number>;
  layout: { type: string; x: number; y: number; w: number; h: number; color: string | null }[];
}

/** A workbench's thumbnail: its card rectangles scaled into a box, kept
 *  in proportion and centred. Groups come first so cards draw over them. */
export function thumbnailRects(layout: ProjectWorkbench["layout"], width: number, height: number, pad = 8) {
  if (!layout.length) return [];
  const minX = Math.min(...layout.map((r) => r.x));
  const minY = Math.min(...layout.map((r) => r.y));
  const maxX = Math.max(...layout.map((r) => r.x + r.w));
  const maxY = Math.max(...layout.map((r) => r.y + r.h));
  const scale = Math.min((width - pad * 2) / Math.max(maxX - minX, 1), (height - pad * 2) / Math.max(maxY - minY, 1));
  const offsetX = (width - (maxX - minX) * scale) / 2;
  const offsetY = (height - (maxY - minY) * scale) / 2;
  return [...layout].sort((a, b) => Number(b.type === "group") - Number(a.type === "group")).map((r) => ({
    type: r.type,
    color: r.color,
    x: offsetX + (r.x - minX) * scale,
    y: offsetY + (r.y - minY) * scale,
    w: Math.max(r.w * scale, 2),
    h: Math.max(r.h * scale, 2),
  }));
}
