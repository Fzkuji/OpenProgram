/**
 * Occlusion and label placement helpers for the desktop control overlay.
 * `occluders` are [x, y, width, height] rectangles in the overlay's own
 * coordinates; cursors and annotations hide when covered by another window
 * in front of the controlled one.
 */
export function coveredPoint(occluders: readonly (readonly number[])[], x: number, y: number): boolean {
  return occluders.some(([ox, oy, ow, oh]) => x >= ox && x < ox + ow && y >= oy && y < oy + oh);
}

export interface OverlayRect {
  x: number;
  y: number;
  width: number;
  height: number;
}

/** Whether any occluder rectangle intersects `rect`. */
export function intersectsOccluder(
  occluders: readonly (readonly number[])[],
  rect: OverlayRect,
): boolean {
  const rx2 = rect.x + Math.max(0, rect.width);
  const ry2 = rect.y + Math.max(0, rect.height);
  return occluders.some(([ox, oy, ow, oh]) => (
    rect.x < ox + ow && rx2 > ox && rect.y < oy + oh && ry2 > oy
  ));
}

/** Whether `rect` is fully covered by a single occluder or has its center occluded. */
export function coveredRect(
  occluders: readonly (readonly number[])[],
  rect: OverlayRect,
): boolean {
  const w = Math.max(0, rect.width);
  const h = Math.max(0, rect.height);
  const cx = rect.x + w / 2;
  const cy = rect.y + h / 2;
  if (coveredPoint(occluders, cx, cy)) return true;
  return occluders.some(([ox, oy, ow, oh]) => (
    rect.x >= ox && rect.y >= oy && rect.x + w <= ox + ow && rect.y + h <= oy + oh
  ));
}

export interface AnnotationLabelTarget {
  kind: "box" | "pin" | "circle" | "arrow" | "text" | "card";
  x: number;
  y: number;
  width: number;
  height: number;
  x2?: number;
  y2?: number;
}

export interface ClampedLabelLayout {
  left: number;
  top: number;
  transform: string;
  maxWidth: number;
  align: "left" | "center" | "right";
  anchorX: number;
  anchorY: number;
}

const LABEL_EDGE_PAD = 12;
const LABEL_MAX_WIDTH = 220;
const LABEL_ESTIMATED_HEIGHT = 22;
const PIN_RING_RADIUS = 14;
const PIN_LABEL_GAP = 6;

/**
 * Compute viewport-clamped coordinates for an annotation's label pill so
 * edge labels never clip off the left/right/top/bottom edges and pin labels
 * sit cleanly clear of the pin ring.
 */
export function clampAnnotationLabel(
  ann: AnnotationLabelTarget,
  viewportWidth: number,
  viewportHeight: number,
): ClampedLabelLayout {
  const rawX =
    ann.kind === "box"
      ? ann.x + ann.width / 2
      : ann.kind === "arrow" && typeof ann.x2 === "number"
        ? (ann.x + ann.x2) / 2
        : ann.x;

  const pinAboveY = ann.y - PIN_RING_RADIUS - PIN_LABEL_GAP - LABEL_ESTIMATED_HEIGHT;
  const pinBelowY = ann.y + PIN_RING_RADIUS + PIN_LABEL_GAP;

  let rawY: number;
  if (ann.kind === "circle") {
    const r = Math.max(12, Math.max(ann.width, ann.height) / 2 || 36);
    rawY = ann.y - r - LABEL_ESTIMATED_HEIGHT - 6;
  } else if (ann.kind === "arrow" && typeof ann.y2 === "number") {
    rawY = Math.min(ann.y, ann.y2) - LABEL_ESTIMATED_HEIGHT - 6;
  } else if (ann.kind === "pin") {
    rawY = pinAboveY >= LABEL_EDGE_PAD
      ? pinAboveY
      : (viewportHeight > 0 && pinBelowY + LABEL_ESTIMATED_HEIGHT + LABEL_EDGE_PAD <= viewportHeight
          ? pinBelowY
          : pinAboveY);
  } else {
    rawY = ann.y - LABEL_ESTIMATED_HEIGHT - 6;
  }

  const safeW = Math.max(LABEL_EDGE_PAD * 2 + 48, viewportWidth);
  const safeH = Math.max(LABEL_EDGE_PAD * 2 + LABEL_ESTIMATED_HEIGHT, viewportHeight);
  const halfCap = LABEL_MAX_WIDTH / 2;

  let left: number;
  let transform: string;
  let align: "left" | "center" | "right";
  let maxWidth: number;

  if (rawX < LABEL_EDGE_PAD + halfCap) {
    left = Math.min(Math.max(LABEL_EDGE_PAD, rawX - 16), safeW - LABEL_EDGE_PAD - 48);
    transform = "none";
    align = "left";
    maxWidth = Math.min(LABEL_MAX_WIDTH, Math.max(48, safeW - left - LABEL_EDGE_PAD));
  } else if (rawX > safeW - LABEL_EDGE_PAD - halfCap) {
    left = Math.max(LABEL_EDGE_PAD + 48, Math.min(safeW - LABEL_EDGE_PAD, rawX + 16));
    transform = "translateX(-100%)";
    align = "right";
    maxWidth = Math.min(LABEL_MAX_WIDTH, Math.max(48, left - LABEL_EDGE_PAD));
  } else {
    left = rawX;
    transform = "translateX(-50%)";
    align = "center";
    maxWidth = LABEL_MAX_WIDTH;
  }

  const top = Math.min(
    Math.max(LABEL_EDGE_PAD, rawY),
    Math.max(LABEL_EDGE_PAD, safeH - LABEL_ESTIMATED_HEIGHT - LABEL_EDGE_PAD),
  );

  return {
    left,
    top,
    transform,
    maxWidth,
    align,
    anchorX: rawX,
    anchorY: ann.y,
  };
}
