/** Aspect-preserving PiP overlay size. Window height is content + 30 CSS px
 *  (30px chrome, no outer border). Native page size/zoom is not changed. */

export type PipRect = { x: number; y: number; width: number; height: number };
/** Where a window may stand. `corner` is the part at the top right that the
 *  pane's own controls occupy, measured from the box's top-right point. */
export type PipBox = PipRect & { corner?: { width: number; height: number } };
export type PipResizeDir = "n" | "ne" | "e" | "se" | "s" | "sw" | "w" | "nw";

export const PIP_HEADER_HEIGHT = 30;
export const PIP_CONTENT_ASPECT = 16 / 9;
export const PIP_RESIZE_DIRS = ["n", "ne", "e", "se", "s", "sw", "w", "nw"] as const;

const SX: Record<PipResizeDir, -1 | 0 | 1> = {
  n: 0, ne: 1, e: 1, se: 1, s: 0, sw: -1, w: -1, nw: -1,
};
const SY: Record<PipResizeDir, -1 | 0 | 1> = {
  n: -1, ne: -1, e: 0, se: 1, s: 1, sw: 1, w: 0, nw: -1,
};

export function pipContentAspect(rect: PipRect): number {
  const contentHeight = rect.height - PIP_HEADER_HEIGHT;
  if (rect.width > 0 && contentHeight > 0) return rect.width / contentHeight;
  return PIP_CONTENT_ASPECT;
}

function minContentWidth(aspect: number, minWidth: number, minHeight: number): number {
  return Math.max(minWidth, Math.max(0, minHeight - PIP_HEADER_HEIGHT) * aspect);
}

function sizeForWidth(
  width: number,
  maxWidth: number,
  maxHeight: number,
  aspect: number,
  minWidth: number,
  minHeight: number,
): { width: number; height: number } {
  const maxW = Math.max(0, maxWidth);
  const maxH = Math.max(0, maxHeight);
  if (maxH <= PIP_HEADER_HEIGHT) {
    return { width: Math.max(0, Math.min(width, maxW)), height: maxH };
  }
  const cap = Math.min(maxW, (maxH - PIP_HEADER_HEIGHT) * aspect);
  let next = Math.max(0, Math.min(width, cap));
  const floor = minContentWidth(aspect, minWidth, minHeight);
  if (floor <= cap && next < floor) next = floor;
  return { width: next, height: next / aspect + PIP_HEADER_HEIGHT };
}

function clampCoord(value: number, start: number, span: number): number {
  const end = start + span;
  return end < start ? start : Math.max(start, Math.min(value, end));
}

function dirOf(dir?: PipResizeDir): PipResizeDir {
  return dir && dir in SX ? dir : "se";
}

function available(origin: PipRect, bounds: PipRect, dir: PipResizeDir): { width: number; height: number } {
  const sx = SX[dir];
  const sy = SY[dir];
  const right = origin.x + origin.width;
  const bottom = origin.y + origin.height;
  const midX = origin.x + origin.width / 2;
  const midY = origin.y + origin.height / 2;
  const boxRight = bounds.x + bounds.width;
  const boxBottom = bounds.y + bounds.height;
  const maxW = sx > 0
    ? boxRight - origin.x
    : sx < 0
      ? right - bounds.x
      : 2 * Math.min(midX - bounds.x, boxRight - midX);
  const maxH = sy > 0
    ? boxBottom - origin.y
    : sy < 0
      ? bottom - bounds.y
      : 2 * Math.min(midY - bounds.y, boxBottom - midY);
  return {
    width: Math.min(bounds.width, Math.max(0, maxW)),
    height: Math.min(bounds.height, Math.max(0, maxH)),
  };
}

function place(origin: PipRect, size: { width: number; height: number }, dir: PipResizeDir): PipRect {
  const sx = SX[dir];
  const sy = SY[dir];
  const x = sx > 0
    ? origin.x
    : sx < 0
      ? origin.x + origin.width - size.width
      : origin.x + origin.width / 2 - size.width / 2;
  const y = sy > 0
    ? origin.y
    : sy < 0
      ? origin.y + origin.height - size.height
      : origin.y + origin.height / 2 - size.height / 2;
  return { x, y, ...size };
}

/** The two boxes that leave `bounds.corner` free: beside it and under it. */
function clearBoxes(bounds: PipBox): { beside: PipRect; under: PipRect } {
  const { x, y, width, height, corner = { width: 0, height: 0 } } = bounds;
  return {
    beside: { x, y, width: Math.max(0, width - corner.width), height },
    under: { x, y: y + corner.height, width, height: Math.max(0, height - corner.height) },
  };
}

function overCorner(rect: PipRect, bounds: PipBox): boolean {
  if (!bounds.corner) return false;
  const { beside, under } = clearBoxes(bounds);
  return rect.x + rect.width > beside.x + beside.width + 1e-6 && rect.y < under.y - 1e-6;
}

/** Positive when `b` shows more of the page than `a`. A window too low for
 *  its page keeps its width, so the width alone does not tell. */
function compareRoom(a: PipRect, b: PipRect): number {
  const page = (rect: PipRect) => rect.width * Math.max(0, rect.height - PIP_HEADER_HEIGHT);
  return page(b) - page(a) || b.height - a.height;
}

/** Resize from any edge or corner. Default `se` keeps the previous bottom-right
 *  handle. Corners project (dx, dy) onto the content-aspect direction with
 *  outward-positive signs. Horizontal edges are width-driven; vertical edges
 *  are height-driven. The opposite corner stays put; the opposite edge keeps
 *  its midpoint. */
export function resizePipRect(
  origin: PipRect,
  dx: number,
  dy: number,
  bounds: PipBox,
  minWidth: number,
  minHeight: number,
  dir: PipResizeDir = "se",
): PipRect {
  const handle = dirOf(dir);
  const sx = SX[handle];
  const sy = SY[handle];
  const aspect = pipContentAspect(origin);
  const rawWidth = sx !== 0 && sy !== 0
    ? origin.width + (sx * dx + (sy * dy) / aspect) / (1 + 1 / (aspect * aspect))
    : sy === 0
      ? origin.width + sx * dx
      : Math.max(0, origin.height + sy * dy - PIP_HEADER_HEIGHT) * aspect;
  const within = (box: PipRect) => {
    const max = available(origin, box, handle);
    return place(origin, sizeForWidth(rawWidth, max.width, max.height, aspect, minWidth, minHeight), handle);
  };
  const next = within(bounds);
  if (!overCorner(next, bounds)) return next;
  // The opposite anchor does not move, so not every box can be reached from it.
  const { beside, under } = clearBoxes(bounds);
  return [beside, under].map(within).filter(rect => !overCorner(rect, bounds))
    .sort(compareRoom)[0] ?? next;
}

/** Fit size into the parent on both axes without stretching. Position may
 *  move so the window stays inside and off the box's corner; resize handles
 *  use `resizePipRect` instead. */
export function clampPipRectAspect(
  rect: PipRect,
  bounds: PipBox,
  minWidth: number,
  minHeight: number,
): PipRect {
  const aspect = pipContentAspect(rect);
  const fit = (box: PipRect): PipRect => {
    const size = sizeForWidth(rect.width, box.width, box.height, aspect, minWidth, minHeight);
    return {
      x: clampCoord(rect.x, box.x, box.width - size.width),
      y: clampCoord(rect.y, box.y, box.height - size.height),
      ...size,
    };
  };
  const placed = fit(bounds);
  if (!overCorner(placed, bounds)) return placed;
  const clear = clearBoxes(bounds);
  const beside = fit(clear.beside);
  const under = fit(clear.under);
  const room = compareRoom(beside, under);
  if (room) return room < 0 ? beside : under;
  return placed.x - beside.x < under.y - placed.y ? beside : under;
}

/** Where a free window belongs once its pane's box has changed: on each
 *  axis it keeps its distance to the side of `before` it sits nearer.
 *  A window by the right edge stays there while the left edge moves (the
 *  sidebar opening, closing or being resized), and the other way round.
 *  The side is read from `rect` and `before` alone, so with `before` held
 *  at the box the window was placed in, the result depends on `after` only. */
export function anchorPipRect(rect: PipRect, before: PipRect, after: PipRect): PipRect {
  const right = rect.x + rect.width / 2 > before.x + before.width / 2;
  const bottom = rect.y + rect.height / 2 > before.y + before.height / 2;
  return {
    ...rect,
    x: rect.x + (right ? after.x + after.width - before.x - before.width : after.x - before.x),
    y: rect.y + (bottom ? after.y + after.height - before.y - before.height : after.y - before.y),
  };
}

/** Where the user put a free window: the rect and the pane box it was put
 *  in. Every later place is derived from this pair and the current box,
 *  never from an earlier derived place, so a box that changes and changes
 *  back returns the window to exactly where it was. */
export type PipPlacement = { rect: PipRect; box: PipBox };

/** The window's place in `box`: the placement carried to `box` with the
 *  side it was placed nearer (anchorPipRect against the placement's own
 *  box), then fitted inside when `fit` gives the minimum size. Without
 *  `fit` (the expanded preview) the place is not clamped. */
export function placePipRect(
  placement: PipPlacement,
  box: PipBox,
  fit: { minWidth: number; minHeight: number } | null,
): PipRect {
  const carried = anchorPipRect(placement.rect, placement.box, box);
  return fit ? clampPipRectAspect(carried, box, fit.minWidth, fit.minHeight) : carried;
}
