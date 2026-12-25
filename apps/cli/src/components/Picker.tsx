import React, { useEffect, useRef, useState } from 'react';
import { Box, useInput, RawAnsi } from '../runtime/index';
import { stringWidth } from '../runtime/ink/stringWidth.js';
import { useColors } from '../theme/ThemeProvider.js';
import { fitCells, paint, paintBg, paintBold, paintStyle } from '../theme/paint.js';
import { usePanelWidth, useTerminalHeight } from '../utils/useTerminalWidth.js';
import { tr } from '../i18n.js';

/** A state before the label, in its colour. */
export interface PickerMark {
  glyph: string;
  tone: 'success' | 'warning' | 'error' | 'primary' | 'muted';
  word?: string;
}

export interface PickerItem<V> {
  label: string;
  description?: string;
  value: V;
  mark?: PickerMark;
  /** Items in a row with the same section stand under one heading. */
  section?: string;
  /** Found by the filter, not shown. */
  keywords?: string;
}

export interface PickerProps<V> {
  title: string;
  items: PickerItem<V>[];
  onSelect: (item: PickerItem<V>) => void;
  onCancel: () => void;
  /** Cap on visible rows. Default 12. */
  maxVisible?: number;
  /** The label's share of the width. By default a third, at most 28 cells. */
  labelShare?: number;
}

const FOOTER = () => tr('type to filter · ↑↓ choose · enter pick · esc cancel', '输入以筛选 · ↑↓ 选择 · enter 确定 · esc 取消');
const RESERVE = 2;     // BottomBar + 1-row margin below the picker box
/** From this many rows a list that does not fit keeps its rule and key hints. */
const ROOMY_ROWS = 10;
const MIN_INNER = 5;   // floor that fits worst case: title + ↑ + 2 visible + ↓

/**
 * Self-contained picker overlay. The body is built into a single
 * pre-styled string array and emitted via <RawAnsi> as one Yoga leaf —
 * the bordered Box's height equals lines.length + 2, so it never drifts
 * past the visible terminal even on tight resizes.
 *
 * Drop priority when the terminal is short (matches user spec):
 *   1. spacers (2 rows, paired) — go first
 *   2. footer hint                — goes next
 *   3. visible row count          — drops to 2 with scroll indicators last
 * Title and the selected row are never sacrificed.
 *
 * This component assumes it owns the screen space below the BottomBar:
 * REPL hides <Welcome> while a picker is mounted so terminal_rows is
 * effectively the picker's own budget.
 */
export function Picker<V>({
  title, items, onSelect, onCancel, maxVisible = 12, labelShare,
}: PickerProps<V>): React.ReactElement {
  const colors = useColors();
  const [index, setIndex] = useState(0);
  const [filter, setFilter] = useState('');
  const rows = useTerminalHeight();
  const panelWidth = usePanelWidth();

  const needle = filter.toLowerCase();
  const named = (it: PickerItem<V>) => it.label.toLowerCase().includes(needle);
  const found = needle
    ? items.filter((it) =>
        named(it) ||
        (it.description?.toLowerCase().includes(needle) ?? false) ||
        (it.keywords?.toLowerCase().includes(needle) ?? false))
    : items;
  // Names before descriptions; a list with sections keeps its order.
  const filtered = needle && !found.some((it) => it.section)
    ? [...found.filter(named), ...found.filter((it) => !named(it))] : found;

  // The choice is an item, not a place: while the list changes under it
  // (conversations start, end and arrive) it stays on the same one.
  const chosen = useRef<V | undefined>(undefined);
  const seen = useRef(items);
  if (seen.current !== items) {
    seen.current = items;
    const at = chosen.current === undefined ? -1 : filtered.findIndex((it) => it.value === chosen.current);
    if (at >= 0 && at !== index) setIndex(at);
  }
  useEffect(() => { chosen.current = index > 0 ? filtered[index]?.value : undefined; });
  useEffect(() => { if (index >= filtered.length) setIndex(0); }, [filtered.length, index]);

  // What is drawn: the items, and a heading where a section starts.
  const shown: Array<{ heading: string } | { item: number }> = [];
  filtered.forEach((it, i) => {
    if (it.section && it.section !== filtered[i - 1]?.section) shown.push({ heading: it.section });
    shown.push({ item: i });
  });
  const selectedAt = Math.max(0, shown.findIndex((row) => 'item' in row && row.item === index));

  useInput((input, key) => {
    if (key.escape) return onCancel();
    if (key.return) { const it = filtered[index]; if (it) onSelect(it); return; }
    const n = Math.max(1, filtered.length);
    if (key.upArrow) return setIndex((i) => (i - 1 + n) % n);
    if (key.downArrow) return setIndex((i) => (i + 1) % n);
    if (key.backspace || key.delete) return setFilter((f) => f.slice(0, -1));
    if (input && !key.ctrl && !key.meta) setFilter((f) => f + input);
  });

  // Pick the richest layout whose row count fits inner budget. The floor
  // (MIN_INNER) is sized so the worst-case minimum layout (visible=2 plus
  // both ↑ and ↓ indicators) always fits — guarantees ansiLines.length
  // never exceeds inner, so content can't leak past the bordered box.
  const inner = Math.max(MIN_INNER, rows - RESERVE - 2 /* border */);
  const wanted = Math.min(maxVisible, shown.length);
  // A long list gives up rows before its rule and its key hints.
  const roomy = inner - rowsNeeded(0, shown.length, true, true);
  const layout =
       roomy < wanted && roomy >= ROOMY_ROWS ? { spacers: true, footer: true, visible: roomy }
     : fits(rowsNeeded(wanted, shown.length, true,  true),  inner) ? { spacers: true,  footer: true,  visible: wanted }
     : fits(rowsNeeded(wanted, shown.length, false, true),  inner) ? { spacers: false, footer: true,  visible: wanted }
     : fits(rowsNeeded(wanted, shown.length, false, false), inner) ? { spacers: false, footer: false, visible: wanted }
     : { spacers: false, footer: false, visible: Math.max(2, inner - 1 - 2) };

  const off = Math.max(0, Math.min(selectedAt - Math.floor(layout.visible / 2),
                                   shown.length - layout.visible));
  const above = Math.max(0, off);
  const below = Math.max(0, shown.length - off - layout.visible);
  const slice = shown.slice(off, off + layout.visible);

  const innerWidth = Math.max(12, panelWidth - 4);
  const labelWidth = Math.max(6, labelShare
    ? Math.floor(innerWidth * labelShare) : Math.min(28, Math.floor(innerWidth / 3)));

  const cPB = paintBold(colors.primary);
  const cM = paint(colors.muted);
  const cB = paint(colors.border);
  const cRule = paint(colors.markdown.hr);
  const selBg = colors.surface.selectionBg;
  const cSelMark = paintStyle({ color: colors.primary, backgroundColor: selBg, bold: true });
  const cSelLabel = paintStyle({ color: colors.text, backgroundColor: selBg, bold: true });
  const cSelDesc = paintStyle({ color: colors.text, backgroundColor: selBg });
  const cSelPad = paintBg(selBg);

  const rawIndicator = filter
    ? `${tr('filter:', '筛选：')} ${filter} · ${filtered.length === 0 ? tr('(no matches)', '（无匹配项）') : `${index + 1}/${filtered.length}`}`
    : (filtered.length === 0 ? tr('(no matches)', '（无匹配项）') : `${index + 1}/${filtered.length}`);
  const indText = fitCells(rawIndicator, Math.max(6, Math.floor(innerWidth * 0.55)), false);
  const titleBudget = Math.max(4, innerWidth - stringWidth(indText) - 1);
  const titleText = fitCells(title, titleBudget, false);
  const pad = Math.max(1, innerWidth - stringWidth(titleText) - stringWidth(indText));

  const lines: string[] = [];
  lines.push(`${cPB(titleText)}${' '.repeat(pad)}${cM(indText)}`);
  if (layout.spacers) lines.push(cRule('─'.repeat(innerWidth)));
  if (above > 0) lines.push(`  ${cB('↑')} ${cM(tr(`${above} more`, `另有 ${above} 项`))}`);
  const marked = items.some((it) => it.mark);
  const lead = marked ? 4 : 2;
  const descBudget = Math.max(0, innerWidth - lead - labelWidth - 2);
  for (let i = 0; i < slice.length; i++) {
    const row = slice[i]!;
    if ('heading' in row) {
      lines.push(cB(fitCells(row.heading, innerWidth)));
      continue;
    }
    const it = filtered[row.item]!;
    const sel = row.item === index;
    const glyph = marked ? `${it.mark?.glyph ?? ' '} ` : '';
    const tone = it.mark ? colors[it.mark.tone] : colors.muted;
    const label = fitCells(it.label, labelWidth);
    const rawDesc = it.description ? fitCells(it.description, descBudget, false) : '';
    const desc = rawDesc ? `  ${rawDesc}` : '';
    const usedCells = lead + labelWidth + (rawDesc ? 2 + stringWidth(rawDesc) : 0);
    const tailPad = Math.max(0, innerWidth - usedCells);
    lines.push(sel
      ? `${cSelMark('▌ ')}${glyph ? paintStyle({ color: tone, backgroundColor: selBg, bold: true })(glyph) : ''}${cSelLabel(label)}${cSelDesc(desc)}${tailPad > 0 ? cSelPad(' '.repeat(tailPad)) : ''}`
      : `  ${glyph ? paint(tone)(glyph) : ''}${label}${cM(desc)}`);
  }
  if (below > 0) lines.push(`  ${cB('↓')} ${cM(tr(`${below} more`, `另有 ${below} 项`))}`);
  if (layout.spacers) lines.push('');
  if (layout.footer) {
    const footerText = innerWidth >= stringWidth(FOOTER()) ? FOOTER() : tr('↑↓ · type · enter · esc', '↑↓ · 输入 · enter · esc');
    lines.push(cM(fitCells(footerText, innerWidth, false)));
  }

  return (
    <Box
      flexDirection="column"
      borderStyle="round"
      borderColor={colors.primary}
      backgroundColor={colors.surface.subtle}
      paddingX={1}
      marginBottom={1}
      width={panelWidth}
      flexShrink={0}
    >
      <RawAnsi lines={lines} width={innerWidth} />
    </Box>
  );
}

function rowsNeeded(visible: number, total: number, spacers: boolean, footer: boolean): number {
  const indicators = visible < total ? 2 : 0; // worst case: both ↑ and ↓
  return 1 /* title */ + (spacers ? 2 : 0) + indicators + visible + (footer ? 1 : 0);
}

function fits(needed: number, budget: number): boolean { return needed <= budget; }
