import type { Rect } from "@/lib/screenshot/geometry";

const DEFAULT_GAP = 6;

/**
 * Clamp the screenshot selection's dimension pill inside the display bounds
 * so it never clips off the top, left, right, or bottom viewport edges even
 * for narrow edge-aligned selections.
 */
export function clampSizePill(
  outline: Rect,
  pill: { width: number; height: number },
  screen: Rect,
  gap = DEFAULT_GAP,
): { x: number; y: number; inside: boolean } {
  const pillW = Math.max(1, pill.width);
  const pillH = Math.max(1, pill.height);
  const minX = screen.x + gap;
  const maxX = Math.max(minX, screen.x + screen.width - pillW - gap);
  const aboveY = outline.y - gap - pillH;
  if (aboveY >= screen.y + gap) {
    return {
      x: Math.min(Math.max(minX, outline.x), maxX),
      y: aboveY,
      inside: false,
    };
  }
  const minY = screen.y + gap;
  const maxY = Math.max(minY, screen.y + screen.height - pillH - gap);
  return {
    x: Math.min(Math.max(minX, outline.x + gap), maxX),
    y: Math.min(Math.max(minY, outline.y + gap), maxY),
    inside: true,
  };
}
