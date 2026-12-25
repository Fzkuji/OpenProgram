/**
 * FormPicker — runtime.form's multi-field form rendered in the input
 * slot (the TUI counterpart of the web composer's FormMode). A
 * kind="form" question carries a flat-object field schema (field name →
 * {type, title, enum, default, …}); this lays the fields out vertically
 * and lets the user fill them in one screen:
 *   - ↑↓            move between fields
 *   - text / number type to edit; Backspace deletes
 *   - boolean       Space toggles
 *   - enum          ←→ cycles the choices
 *   - Enter         submit all fields through execution.wait.answer
 *   - Esc           execution.wait.decline
 *
 * Mirrors apps/web/components/chat/composer/modes/question/form-mode.tsx so
 * both surfaces resolve runtime.form identically.
 */
import React, { useState } from 'react';
import { Box, RawAnsi, useInput } from '../../../runtime/index';
import { stringWidth } from '../../../runtime/ink/stringWidth.js';
import { wrapAnsi } from '../../../runtime/ink/wrapAnsi.js';
import { useColors } from '../../../theme/ThemeProvider.js';
import { fitCells, paint, paintBold, paintSelectionRow, tailCells } from '../../../theme/paint.js';
import { usePanelWidth, useTerminalHeight } from '../../../utils/useTerminalWidth.js';
import type { PendingDecision, FormFieldSchema } from '../types.js';
import { replyAction, rejectAction, type Answering } from '../questionDecision.js';
import { tr } from '../../../i18n.js';

type FieldValue = string | boolean;

interface FormPickerProps {
  client: Answering;
  decision: PendingDecision;
  onResolve: (id: string) => void;
}

function seed(f: FormFieldSchema): FieldValue {
  if (f.default !== undefined) return typeof f.default === 'boolean' ? f.default : String(f.default);
  if (f.type === 'boolean') return false;
  if (f.enum && f.enum.length) return f.enum[0]!;
  return '';
}

export function FormPicker({ client, decision: q, onResolve }: FormPickerProps): React.ReactElement {
  const colors = useColors();
  const panelWidth = usePanelWidth();
  const termRows = useTerminalHeight();
  const fields = q.schema ?? {};
  const names = Object.keys(fields); // insertion order = display order
  const [cursor, setCursor] = useState(0);
  const [values, setValues] = useState<Record<string, FieldValue>>(() => {
    const init: Record<string, FieldValue> = {};
    for (const n of names) init[n] = seed(fields[n]!);
    return init;
  });

  const setVal = (name: string, v: FieldValue): void =>
    setValues((cur) => ({ ...cur, [name]: v }));

  const submit = (): void => {
    const answer: Record<string, unknown> = {};
    for (const n of names) {
      const f = fields[n]!;
      const v = values[n];
      if ((f.type === 'integer' || f.type === 'number') && typeof v === 'string') {
        answer[n] = v === '' ? null : Number(v);
      } else {
        answer[n] = v;
      }
    }
    client.send(replyAction(q, answer));
    onResolve(q.id);
  };

  useInput((input, key) => {
    if (key.escape) {
      client.send(rejectAction(q));
      onResolve(q.id);
      return;
    }
    if (key.return) return submit();
    const n = Math.max(1, names.length);
    if (key.upArrow) return setCursor((i) => (i - 1 + n) % n);
    if (key.downArrow) return setCursor((i) => (i + 1) % n);

    const name = names[cursor];
    if (name === undefined) return;
    const f = fields[name]!;

    if (f.type === 'boolean') {
      if (input === ' ') return setVal(name, !values[name]);
      return;
    }
    if (f.enum && f.enum.length) {
      const opts = f.enum;
      const idx = Math.max(0, opts.indexOf(String(values[name])));
      if (key.leftArrow) return setVal(name, opts[(idx - 1 + opts.length) % opts.length]!);
      if (key.rightArrow) return setVal(name, opts[(idx + 1) % opts.length]!);
      return;
    }
    // text / number free edit
    if (key.backspace || key.delete) {
      return setVal(name, String(values[name] ?? '').slice(0, -1));
    }
    if (input && !key.ctrl && !key.meta) {
      let t = input.replace(/[\x00-\x1f\x7f]/g, '');
      if (f.type === 'integer' || f.type === 'number') t = t.replace(/[^0-9.\-]/g, '');
      if (t) setVal(name, String(values[name] ?? '') + t);
    }
  });

  const innerWidth = Math.max(12, panelWidth - 4);
  const cPB = paintBold(colors.primary);
  const cM = paint(colors.muted);
  const cT = paint(colors.text);
  const cRule = paint(colors.markdown.hr);

  const lines: string[] = [];
  lines.push(cPB(fitCells(tr('Fill in the form', '填写表单'), innerWidth, false)));
  lines.push(cRule('─'.repeat(innerWidth)));
  for (const l of wrapAnsi(q.prompt, innerWidth, { hard: true, trim: false }).split('\n')) {
    lines.push(cPB(l));
  }
  if (q.detail) {
    for (const l of wrapAnsi(q.detail, innerWidth, { hard: true, trim: false }).split('\n')) {
      lines.push(cM(l));
    }
  }
  lines.push('');

  const descW = Math.max(6, innerWidth - 4);
  const rowBudget = Math.max(1, innerWidth - 2);
  const activeDesc = fields[names[cursor] ?? '']?.description;
  const activeDescLines = activeDesc
    ? wrapAnsi(activeDesc, descW, { hard: true, trim: false }).split('\n').length
    : 0;
  const rawAvail = Math.max(1, termRows - lines.length - activeDescLines - 6 /* blank+footer+border(2)+marginBottom+BottomBar */);
  const maxFields = names.length > rawAvail ? Math.max(1, rawAvail - 2) : rawAvail;
  const visibleCount = Math.min(maxFields, names.length);
  const off = Math.max(0, Math.min(cursor - Math.floor(visibleCount / 2), names.length - visibleCount));
  const above = off;
  const below = Math.max(0, names.length - off - visibleCount);

  if (above > 0) lines.push(cM(tr(`  ↑ ${above} more`, `  ↑ 另有 ${above} 项`)));
  for (let i = off; i < off + visibleCount; i++) {
    const name = names[i]!;
    const f = fields[name]!;
    const sel = i === cursor;
    const label = f.title || name;
    let row: string;
    if (f.type === 'boolean') {
      row = `${label}: ${values[name] ? '[x]' : '[ ]'}`;
    } else if (f.enum && f.enum.length) {
      row = `${label}: ‹ ${String(values[name])} ›`;
    } else if (sel) {
      const maxLabelW = Math.min(stringWidth(label), Math.max(6, Math.floor((innerWidth - 6) * 0.45)));
      const labelClipped = fitCells(label, maxLabelW, false);
      const valBudget = Math.max(2, innerWidth - 2 - stringWidth(labelClipped) - 2 - 1);
      const clipped = tailCells(String(values[name] ?? ''), valBudget);
      row = `${labelClipped}: ${clipped.prefix ? '…' : ''}${clipped.text}█`;
    } else {
      row = `${label}: ${String(values[name] ?? '')}`;
    }
    lines.push(sel ? paintSelectionRow(row, innerWidth, colors) : `  ${cT(fitCells(row, rowBudget, false))}`);
    if (sel && f.description) {
      for (const dl of wrapAnsi(f.description, descW, { hard: true, trim: false }).split('\n')) {
        lines.push(`    ${cM(dl)}`);
      }
    }
  }
  if (below > 0) lines.push(cM(tr(`  ↓ ${below} more`, `  ↓ 另有 ${below} 项`)));

  lines.push('');
  const footerFull = tr('↑↓ field · type/←→/space edit · enter submit · esc cancel', '↑↓ 字段 · 输入/←→/space 编辑 · enter 提交 · esc 取消');
  const footer = stringWidth(footerFull) <= innerWidth
    ? footerFull
    : tr('↑↓ field · edit · enter · esc', '↑↓ 字段 · 编辑 · enter · esc');
  lines.push(cM(fitCells(footer, innerWidth, false)));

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
