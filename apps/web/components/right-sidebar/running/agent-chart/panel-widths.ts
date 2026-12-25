/** The widths of the chart and of the right sidebar around it. Apart from the
 *  chart's model, so the sidebar knows its widths without the chart's code. */
export const COLUMN_WIDTH = 256;

/** The most columns the chart shows side by side. */
export const MAX_COLUMNS = 3;
/** What the right sidebar takes around the chart: the card's gutter (16)
 *  and the Activity page's own padding (16). */
export const PANEL_INSET = 32;

/** The sidebar width at which exactly `count` columns fit at their natural
 *  width: the sidebar's snaps, the first of them its default. */
export const panelWidthFor = (count: number): number => count * COLUMN_WIDTH + PANEL_INSET;
export const PANEL_SNAP_WIDTHS: readonly number[] = Array.from({ length: MAX_COLUMNS }, (_, index) => panelWidthFor(index + 1));
