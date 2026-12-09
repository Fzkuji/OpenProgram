import { useTerminalSize } from '../runtime/index';

/** Floor so a transient resize (e.g. sliding the window narrow) doesn't
 * propagate negative widths into Ink and crash the layout. */
export const MIN_PANEL_WIDTH = 24;

/**
 * Returns the current terminal column count and re-renders when the
 * window resizes via Ink's single-source-of-truth TerminalSizeContext.
 */
export function useTerminalWidth(): number {
  return useTerminalSize().columns;
}

/**
 * Width every top-level panel uses so Welcome / input box / bottom bar
 * line up edge-to-edge with the terminal viewport. The Ink runtime owns
 * the full-screen cell grid, so top-level panels should use the reported
 * column count instead of leaving a one-sided gutter.
 */
export function usePanelWidth(): number {
  const cols = useTerminalWidth();
  return Math.max(MIN_PANEL_WIDTH, cols);
}

/** Returns the current terminal row count, re-renders on resize. */
export function useTerminalHeight(): number {
  return useTerminalSize().rows;
}
