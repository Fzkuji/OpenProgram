import chalk from 'chalk';
import type { ColorTheme, ThemeColor } from './themes.js';
import { applyTextStyles, colorize } from '../runtime/ink/colorize.js';
import { stringWidth } from '../runtime/ink/stringWidth.js';
import type { TextStyles } from '../runtime/ink/styles.js';
import { getGraphemeSegmenter } from '../runtime/utils/intl.js';

export const paint = (color: ThemeColor) =>
  (text: string): string => colorize(text, color, 'foreground');

export const paintBold = (color: ThemeColor) =>
  (text: string): string => colorize(chalk.bold(text), color, 'foreground');

export const paintBg = (color: ThemeColor) =>
  (text: string): string => colorize(text, color, 'background');

export const paintStyle = (styles: TextStyles) =>
  (text: string): string => applyTextStyles(text, styles);

/** Truncate/pad string by terminal display cells (CJK/emoji safe). */
export function fitCells(s: string, w: number, padRight = true): string {
  if (w <= 0) return '';
  const total = stringWidth(s);
  if (total <= w) {
    return padRight ? s + ' '.repeat(w - total) : s;
  }
  const target = w > 1 ? w - 1 : w;
  let used = 0;
  let out = '';
  for (const { segment } of getGraphemeSegmenter().segment(s)) {
    const segW = Math.max(0, stringWidth(segment));
    if (used + segW > target) break;
    out += segment;
    used += segW;
  }
  if (w > 1) {
    out += '…';
    used += 1;
  }
  return padRight && used < w ? out + ' '.repeat(w - used) : out;
}

/** Fill `s` up to `w` terminal cells; a Chinese character takes two. Never shortens it. */
export const padCells = (s: string, w: number): string => s + ' '.repeat(Math.max(0, w - stringWidth(s)));

/**
 * Keep the visible tail of a single-line input within `w` terminal display cells
 * (CJK/emoji safe), prepending `…` when truncated.
 */
export function tailCells(s: string, w: number): { prefix: boolean; text: string } {
  if (w <= 0) return { prefix: false, text: '' };
  if (stringWidth(s) <= w) return { prefix: false, text: s };
  if (w === 1) return { prefix: true, text: '' };
  const budget = w - 1;
  const segs = Array.from(getGraphemeSegmenter().segment(s), (x) => x.segment);
  let used = 0;
  let startIdx = segs.length;
  for (let i = segs.length - 1; i >= 0; i--) {
    const sw = Math.max(0, stringWidth(segs[i]!));
    if (used + sw > budget) break;
    used += sw;
    startIdx = i;
  }
  return { prefix: true, text: segs.slice(startIdx).join('') };
}

/** Render a full-width highlighted selection row for RawAnsi panels. */
export function paintSelectionRow(
  text: string,
  innerWidth: number,
  colors: ColorTheme,
): string {
  const selBg = colors.surface.selectionBg;
  const mark = paintStyle({ color: colors.primary, backgroundColor: selBg, bold: true })('▌ ');
  const clipped = fitCells(text, Math.max(1, innerWidth - 2), true);
  return mark + paintStyle({ color: colors.text, backgroundColor: selBg, bold: true })(clipped);
}
