/**
 * MultiAskPicker — runtime.ask_many in the TUI input slot: a packed group
 * of questions answered one screen with switching, submitted together.
 *
 * Mirrors the web MultiAskMode (multi-ask-mode.tsx):
 *   - ←/→ (or Tab)  switch between questions
 *   - ↑/↓           move within the current question's options
 *   - Space         toggle (multi); Enter on an option picks it (single →
 *                   auto-advance to next), or submits the whole group once
 *                   every question is answered
 *   - type          free text for the current question (allow_custom)
 *   - Ctrl+Enter    submit the whole group (when all answered)
 *   - Esc           reject the group
 *
 * Answer is a list (one per question): str for single / free-text,
 * string[] for multi. Sent through execution.wait.answer.
 */
import React, { useState } from 'react';
import { Box, RawAnsi, useInput } from '../../../runtime/index';
import { stringWidth } from '../../../runtime/ink/stringWidth.js';
import { wrapAnsi } from '../../../runtime/ink/wrapAnsi.js';
import { useColors } from '../../../theme/ThemeProvider.js';
import { fitCells, paint, paintBold, paintSelectionRow, tailCells } from '../../../theme/paint.js';
import { usePanelWidth, useTerminalHeight } from '../../../utils/useTerminalWidth.js';
import type { PendingDecision, AskOne } from '../types.js';
import { replyAction, rejectAction, type Answering } from '../questionDecision.js';
import { tr } from '../../../i18n.js';

interface MultiAskPickerProps {
  client: Answering;
  decision: PendingDecision;
  onResolve: (id: string) => void;
}

type One = { picked: Set<string>; custom: string };

function answered(a: One): boolean {
  return a.picked.size > 0 || a.custom.trim().length > 0;
}

function finalize(q: AskOne, a: One): string | string[] {
  const arr = Array.from(a.picked);
  if (a.custom.trim()) arr.push(a.custom.trim());
  return q.multi ? arr : (arr[0] ?? '');
}

export function MultiAskPicker({ client, decision: q, onResolve }: MultiAskPickerProps): React.ReactElement {
  const colors = useColors();
  const panelWidth = usePanelWidth();
  const termRows = useTerminalHeight();
  const questions = q.questions ?? [];
  const [qi, setQi] = useState(0);   // current question index
  const [oi, setOi] = useState(0);   // option cursor within current question
  const [answers, setAnswers] = useState<One[]>(() =>
    questions.map(() => ({ picked: new Set<string>(), custom: '' })),
  );

  const cur = questions[qi];
  const curAns = answers[qi] ?? { picked: new Set<string>(), custom: '' };
  const allAnswered = answers.every(answered);

  const patch = (i: number, next: Partial<One>): void =>
    setAnswers((cur) => cur.map((a, k) => (k === i ? { ...a, ...next } : a)));

  const submit = (given = answers): void => {
    const value = questions.map((qq, i) => finalize(qq, given[i]!));
    client.send(replyAction(q, value));
    onResolve(q.id);
  };

  useInput((input, key) => {
    if (key.escape) {
      client.send(rejectAction(q));
      onResolve(q.id);
      return;
    }
    // Ctrl+Enter submits the whole group when complete.
    if (key.return && (key.ctrl || key.meta)) {
      if (allAnswered) submit();
      return;
    }
    // Switch questions: ←/→ or Tab (shift+tab goes back). The REPL's
    // global permission-cycle skips shift+tab while a picker is open,
    // so there's no double-fire here.
    const nq = Math.max(1, questions.length);
    if (key.leftArrow || (key.tab && key.shift)) { setQi((i) => (i - 1 + nq) % nq); setOi(0); return; }
    if (key.rightArrow || (key.tab && !key.shift)) { setQi((i) => (i + 1) % nq); setOi(0); return; }

    if (!cur) return;
    const opts = cur.options;
    const no = Math.max(1, opts.length);
    if (key.upArrow) return setOi((i) => (i - 1 + no) % no);
    if (key.downArrow) return setOi((i) => (i + 1) % no);

    if (cur.multi && input === ' ') {
      const opt = opts[oi];
      if (opt === undefined) return;
      const next = new Set(curAns.picked);
      next.has(opt) ? next.delete(opt) : next.add(opt);
      return patch(qi, { picked: next });
    }
    if (key.return) {
      // On an option: single → pick + auto-advance; multi → just (de)pick.
      const opt = opts[oi];
      if (opt !== undefined && !cur.multi) {
        // Text typed for this question is its answer, not the option the cursor stands on.
        const next = answers.map((a, k) => (k === qi && !a.custom.trim() ? { picked: new Set([opt]), custom: '' } : a));
        setAnswers(next);
        if (qi < questions.length - 1) { setQi(qi + 1); setOi(0); }
        else if (next.every(answered)) submit(next);
        return;
      }
      if (allAnswered) submit();
      return;
    }
    // Free text.
    if (cur.allow_custom) {
      if (key.backspace || key.delete) return patch(qi, { custom: curAns.custom.slice(0, -1) });
      if (input && !key.ctrl && !key.meta) {
        const t = input.replace(/[\x00-\x1f\x7f]/g, '');
        if (t) patch(qi, { custom: curAns.custom + t });
      }
    }
  });

  const innerWidth = Math.max(12, panelWidth - 4);
  const cP = paint(colors.primary);
  const cPB = paintBold(colors.primary);
  const cM = paint(colors.muted);
  const cT = paint(colors.text);
  const cS = paint(colors.success);
  const cRule = paint(colors.markdown.hr);

  const lines: string[] = [];
  // Header: badge + colored progress dots (when width permits) + N/M.
  const counter = `${qi + 1}/${questions.length}`;
  const dotsPlainW = questions.length > 0 ? questions.length * 2 - 1 : 0;
  const headingLabel = tr('Input needed', '需要你输入');
  if (stringWidth(headingLabel) + 3 + dotsPlainW + 2 + stringWidth(counter) <= innerWidth) {
    const dots = questions.map((_, i) =>
      i === qi ? cP('●') : answered(answers[i]!) ? cS('◉') : cM('○')).join(' ');
    lines.push(`${cPB(headingLabel)}   ${dots}  ${cM(counter)}`);
  } else {
    const titleBudget = Math.max(4, innerWidth - stringWidth(counter) - 1);
    const titleClip = fitCells(headingLabel, titleBudget, false);
    const gap = Math.max(1, innerWidth - stringWidth(titleClip) - stringWidth(counter));
    lines.push(`${cPB(titleClip)}${' '.repeat(gap)}${cM(counter)}`);
  }
  lines.push(cRule('─'.repeat(innerWidth)));
  if (q.prompt) {
    for (const l of wrapAnsi(q.prompt, innerWidth, { hard: true, trim: false }).split('\n')) {
      lines.push(cM(l));
    }
  }
  lines.push('');

  if (cur) {
    for (const l of wrapAnsi(cur.prompt, innerWidth, { hard: true, trim: false }).split('\n')) {
      lines.push(cPB(l));
    }
    const optBudget = Math.max(1, innerWidth - 2);
    const postLines = (cur.allow_custom ? 1 : 0) + 2;
    const availOptRows = Math.max(2, termRows - lines.length - postLines - 5);
    let optStart = 0;
    let visibleOpts = cur.options.length;
    if (cur.options.length > availOptRows) {
      const windowCap = Math.max(1, availOptRows - 2);
      visibleOpts = Math.min(cur.options.length, windowCap);
      optStart = Math.max(0, Math.min(oi - Math.floor(visibleOpts / 2), cur.options.length - visibleOpts));
    }
    const optAbove = optStart;
    const optBelow = Math.max(0, cur.options.length - optStart - visibleOpts);
    if (optAbove > 0) lines.push(cM(tr(`  ↑ ${optAbove} more`, `  ↑ 另有 ${optAbove} 项`)));
    for (let i = optStart; i < optStart + visibleOpts; i++) {
      const opt = cur.options[i]!;
      const sel = i === oi;
      const mark = cur.multi ? (curAns.picked.has(opt) ? '[x] ' : '[ ] ') : '';
      lines.push(sel
        ? paintSelectionRow(mark + opt, innerWidth, colors)
        : `  ${cT(fitCells(mark + opt, optBudget, false))}`);
    }
    if (optBelow > 0) lines.push(cM(tr(`  ↓ ${optBelow} more`, `  ↓ 另有 ${optBelow} 项`)));
    if (cur.allow_custom) {
      const valBudget = Math.max(1, innerWidth - 11); // '  custom: ' (10) + '█' (1)
      const clipped = tailCells(curAns.custom, valBudget);
      const shown = `${clipped.prefix ? '…' : ''}${clipped.text}`;
      lines.push(`  ${cM(tr('custom: ', '自定义：'))}${cT(shown)}${cP('█')}`);
    }
  }

  lines.push('');
  const footer =
    innerWidth >= 74 ? tr('←→/tab switch · ↑↓ choose · space toggle · enter select · esc reject', '←→/tab 切换 · ↑↓ 选择 · space 勾选 · enter 确定 · esc 拒绝')
    : innerWidth >= 42 ? tr('←→/tab · ↑↓ pick · enter · esc reject', '←→/tab · ↑↓ 选择 · enter · esc 拒绝')
    : '←→ · ↑↓ · enter · esc';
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
