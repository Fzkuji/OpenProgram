/**
 * <MultiSelect> — pick multiple items with space-toggle, enter-confirm.
 *
 * The standard pattern for "configure tools" / "enable channels" /
 * "tag filters" UIs. Visual is similar to <Select> but each row
 * renders [x]/[ ] to indicate selection state; ↑↓ moves cursor,
 * space toggles, enter commits the entire selection set, esc
 * cancels.
 *
 * Filter (typed text) narrows visible items just like Select.
 *
 * The component is implemented with the same RawAnsi technique as
 * Picker — single Yoga leaf, no per-row Box churn during cursor
 * moves (matters when there are 50+ items).
 */
import React, { useEffect, useState } from 'react';
import { Box, RawAnsi, useInput } from '../runtime/index';
import { stringWidth } from '../runtime/ink/stringWidth.js';
import { useColors } from '../theme/ThemeProvider.js';
import { fitCells, paint, paintBold, paintSelectionRow } from '../theme/paint.js';
import { useTerminalSize } from './hooks.js';
import { tr } from '../i18n.js';

export interface MultiSelectOption<V = string> {
  label: string;
  description?: string;
  value: V;
  /** Initial state. Default false. */
  initiallyChecked?: boolean;
}

export interface MultiSelectProps<V = string> {
  title: string;
  options: MultiSelectOption<V>[];
  onSubmit: (values: V[]) => void;
  onCancel?: () => void;
  /** → on a row: show what is behind it. The selection stays open. */
  onShow?: (value: V) => void;
  maxVisible?: number;
}

const FOOTER = () => tr('space toggle · ↑↓ move · enter confirm · esc cancel', 'space 勾选 · ↑↓ 移动 · enter 确认 · esc 取消');

export function MultiSelect<V = string>({
  title, options, onSubmit, onCancel, onShow, maxVisible = 12,
}: MultiSelectProps<V>): React.ReactElement {
  const colors = useColors();
  const { columns: cols, rows: termRows } = useTerminalSize();
  const [index, setIndex] = useState(0);
  const [filter, setFilter] = useState('');
  const [checked, setChecked] = useState<Set<number>>(() => {
    const init = new Set<number>();
    options.forEach((o, i) => { if (o.initiallyChecked) init.add(i); });
    return init;
  });

  // Maintain mapping between filtered display index and original
  // index. Toggling a filtered row should toggle the original.
  const needle = filter.toLowerCase();
  const filteredPairs = options
    .map((o, i) => ({ o, i }))
    .filter(({ o }) =>
      !needle
        || o.label.toLowerCase().includes(needle)
        || (o.description?.toLowerCase().includes(needle) ?? false));

  useEffect(() => {
    if (index >= filteredPairs.length) setIndex(0);
  }, [filteredPairs.length, index]);

  useInput((input, key) => {
    if (key.escape) return onCancel?.();
    if (key.return) {
      const out: V[] = [];
      checked.forEach((i) => out.push(options[i]!.value));
      onSubmit(out);
      return;
    }
    const n = Math.max(1, filteredPairs.length);
    if (key.upArrow) return setIndex((i) => (i - 1 + n) % n);
    if (key.downArrow) return setIndex((i) => (i + 1) % n);
    if (key.rightArrow && onShow) {
      const row = filteredPairs[index]?.o;
      if (row) onShow(row.value);
      return;
    }
    if (input === ' ') {
      const orig = filteredPairs[index]?.i;
      if (orig === undefined) return;
      setChecked((s) => {
        const next = new Set(s);
        if (next.has(orig)) next.delete(orig);
        else next.add(orig);
        return next;
      });
      return;
    }
    if (key.backspace || key.delete) return setFilter((f) => f.slice(0, -1));
    if (input && !key.ctrl && !key.meta && input >= '!') {
      setFilter((f) => f + input);
    }
  });

  const panelWidth = Math.max(24, cols);
  const innerWidth = Math.max(12, panelWidth - 4);
  const rawAvail = Math.max(1, termRows - 8 /* border(2)+title+rule+blank+footer+marginBottom+BottomBar */);
  const maxRowsForItems = Math.max(
    1,
    Math.min(maxVisible, filteredPairs.length > rawAvail ? rawAvail - 2 : rawAvail),
  );
  const visible = Math.min(maxRowsForItems, filteredPairs.length);
  const off = Math.max(0, Math.min(
    index - Math.floor(visible / 2),
    filteredPairs.length - visible,
  ));
  const above = Math.max(0, off);
  const below = Math.max(0, filteredPairs.length - off - visible);

  const cPB = paintBold(colors.primary);
  const cM = paint(colors.muted);
  const cB = paint(colors.border);
  const cRule = paint(colors.markdown.hr);

  const lines: string[] = [];
  const rawIndicator = filter
    ? tr(`filter: ${filter} · ${filteredPairs.length}/${options.length} · ${checked.size} checked`, `筛选：${filter} · ${filteredPairs.length}/${options.length} · 已勾选 ${checked.size} 项`)
    : tr(`${checked.size}/${options.length} checked`, `已勾选 ${checked.size}/${options.length} 项`);
  const indText = fitCells(rawIndicator, Math.max(6, Math.floor(innerWidth * 0.55)), false);
  const titleText = fitCells(title, Math.max(4, innerWidth - stringWidth(indText) - 1), false);
  const pad = Math.max(1, innerWidth - stringWidth(titleText) - stringWidth(indText));
  lines.push(`${cPB(titleText)}${' '.repeat(pad)}${cM(indText)}`);
  lines.push(cRule('─'.repeat(innerWidth)));
  if (above > 0) lines.push(`  ${cB('↑')} ${cM(tr(`${above} more`, `另有 ${above} 项`))}`);

  const slice = filteredPairs.slice(off, off + visible);
  const rowBudget = Math.max(1, innerWidth - 2);
  for (let i = 0; i < slice.length; i++) {
    const { o, i: orig } = slice[i]!;
    const sel = off + i === index;
    const mark = checked.has(orig) ? '[x]' : '[ ]';
    const labelPart = `${mark} ${o.label}`;
    if (sel) {
      const fullText = o.description ? `${labelPart}  ${o.description}` : labelPart;
      lines.push(paintSelectionRow(fullText, innerWidth, colors));
    } else {
      const clippedLabel = fitCells(labelPart, rowBudget, false);
      const rem = Math.max(0, rowBudget - stringWidth(clippedLabel) - 2);
      const clippedDesc = o.description && rem > 2 ? `  ${fitCells(o.description, rem, false)}` : '';
      lines.push(`  ${clippedLabel}${cM(clippedDesc)}`);
    }
  }
  if (below > 0) lines.push(`  ${cB('↓')} ${cM(tr(`${below} more`, `另有 ${below} 项`))}`);

  lines.push('');
  const footer = onShow ? FOOTER().replace(' · enter', tr(' · → show · enter', ' · → 显示 · enter')) : FOOTER();
  const footerText = innerWidth >= stringWidth(footer) ? footer : tr(`space · ↑↓${onShow ? tr(' · → show', ' · → 显示') : ''} · enter · esc`, `space · ↑↓${onShow ? tr(' · → show', ' · → 显示') : ''} · enter · esc`);
  lines.push(cM(fitCells(footerText, innerWidth, false)));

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
