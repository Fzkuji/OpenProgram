export const MIN_COMPOSER_HEIGHT = 184;
export const POPOVER_HEADROOM = 300;
export const STAGE_VERTICAL_CLEARANCE = 12;

export interface LiveComposerHeightInput {
  floor: number;
  measuredContentHeight: number;
  popupOpen: boolean;
  measuredPopupHeight?: number;
  maxHeight?: number;
}

/**
 * Compute the transparent overlay window height for the floating live composer.
 * Always adds popup headroom ON TOP of the live content height (`baseHeight`),
 * never just the post-settle `floor`, so menus opening above multi-line prompts
 * or confirmation cards never clip against the top of the overlay window.
 */
export function computeLiveComposerTargetHeight({
  floor,
  measuredContentHeight,
  popupOpen,
  measuredPopupHeight = 0,
  maxHeight,
}: LiveComposerHeightInput): number {
  const baseHeight = Math.max(
    floor,
    Math.ceil(measuredContentHeight) + STAGE_VERTICAL_CLEARANCE,
  );
  const rawHeight = popupOpen
    ? baseHeight + Math.max(POPOVER_HEADROOM, Math.ceil(measuredPopupHeight) + STAGE_VERTICAL_CLEARANCE)
    : baseHeight;
  if (typeof maxHeight === "number" && Number.isFinite(maxHeight) && maxHeight > 0) {
    return Math.min(rawHeight, Math.round(maxHeight));
  }
  return rawHeight;
}

/** Clamp an explicit box width so horizontal stage padding stays inside the viewport. */
export function clampLiveComposerBoxWidth(
  exactBoxWidth: number | null,
  viewportWidth: number,
  horizontalGutter = 24,
): number | null {
  if (!exactBoxWidth) return null;
  if (!Number.isFinite(viewportWidth) || viewportWidth <= 0) return exactBoxWidth;
  const available = Math.max(240, Math.floor(viewportWidth - horizontalGutter * 2));
  return Math.min(exactBoxWidth, available);
}
