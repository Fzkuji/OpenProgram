/**
 * Shared hooks for the OpenProgram TUI Kit.
 *
 *   useTerminalSize()   re-exported from the local runtime — every component
 *                       that cares about resize should use this, NOT
 *                       process.stdout subscriptions (race against ink
 *                       internal layout). Throws when called outside of
 *                       a <Shell>/<App> tree.
 *
 *   useBreakpoint()     discrete responsive class. Default thresholds
 *                       roughly mirror common terminal widths:
 *                         < 60 cols  → 'xs'   (tiny pane / split)
 *                         < 100 cols → 'sm'
 *                         < 140 cols → 'md'
 *                         else       → 'lg'

 */
import { useTerminalSize as inkUseTerminalSize, type TerminalSize } from '../runtime/index';

export type { TerminalSize };

export function useTerminalSize(): TerminalSize {
  return inkUseTerminalSize();
}

export type Breakpoint = 'xs' | 'sm' | 'md' | 'lg';

export interface BreakpointThresholds {
  xs?: number;
  sm?: number;
  md?: number;
}

export function useBreakpoint(
  thresholds: BreakpointThresholds = {},
): Breakpoint {
  const { columns } = useTerminalSize();
  const xs = thresholds.xs ?? 60;
  const sm = thresholds.sm ?? 100;
  const md = thresholds.md ?? 140;
  if (columns < xs) return 'xs';
  if (columns < sm) return 'sm';
  if (columns < md) return 'md';
  return 'lg';
}
