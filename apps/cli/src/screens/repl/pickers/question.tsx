/**
 * QuestionPicker — runtime.ask / confirm / tool-approval rendered in the
 * input slot (the TUI counterpart of the web composer's question /
 * approval mode). One self-contained component owns its own `useInput`
 * so the prompt, option list, and free-text line coordinate on one
 * screen — unlike Picker / MultiSelect / LineInput, each of which grabs
 * `useInput` exclusively and can't be stacked.
 *
 * Behaviour mirrors web/components/chat/composer/modes/question/
 * question-mode.tsx so both surfaces resolve identically:
 *   - options + single / confirm → ↑↓ choose, Enter submits that option
 *   - options + multi            → ↑↓ move, Space toggles, Enter submits set
 *   - allow_custom               → start typing to enter free text; Enter
 *                                  submits it (single) or appends to the set
 *   - approval (kind)            → a danger summary (tool + args) above the
 *                                  scopes the request offers and Deny; text
 *                                  typed there goes to the model with a denial
 *   - Esc / reject               → decline
 *
 * The queue head is popped optimistically (onResolve) so the next decision
 * surfaces without waiting for the Worker's receipt; `sendAnswer`
 * (questionDecision.ts) puts a refused one back.
 */
import React, { useState } from 'react';
import { Box, RawAnsi, useInput } from '../../../runtime/index';
import { stringWidth } from '../../../runtime/ink/stringWidth.js';
import { wrapAnsi } from '../../../runtime/ink/wrapAnsi.js';
import { useColors } from '../../../theme/ThemeProvider.js';
import { fitCells, paint, paintBold, paintSelectionRow, tailCells } from '../../../theme/paint.js';
import { usePanelWidth, useTerminalHeight } from '../../../utils/useTerminalWidth.js';
import { plainRequest } from '../../../../../web/lib/interface-view/plain-request.ts';
import { useSimpleView } from '../../../utils/interfaceView.js';
import type { PendingDecision } from '../types.js';
import { approvalPrompt, approve, replyAction, rejectAction, type Answering } from '../questionDecision.js';
import { FormPicker } from './form.js';
import { SecureFormPicker } from './secure-form.js';
import { MultiAskPicker } from './multi-ask.js';
import { tr } from '../../../i18n.js';

interface QuestionPickerProps {
  client: Answering;
  decision: PendingDecision;
  /** Pop this decision from the queue (optimistic, local). */
  onResolve: (id: string) => void;
}

/** Format approval args into up to `cap` concise `key: value` lines. */
function formatArgLines(
  args: Record<string, unknown> | undefined,
  maxWidth: number,
  cap = 4,
): string[] {
  if (!args) return [];
  const entries = Object.entries(args);
  if (entries.length === 0) return [];
  const shown = entries.slice(0, cap).map(([k, v]) => {
    const raw =
      typeof v === 'string'
        ? v.replace(/\s+/g, ' ')
        : JSON.stringify(v) ?? String(v);
    return fitCells(`  ${k}: ${raw}`, maxWidth, false);
  });
  if (entries.length > cap) {
    shown.push(tr(`  … +${entries.length - cap} more arg${entries.length - cap === 1 ? '' : 's'}`, `  … 另有 ${entries.length - cap} 个参数`));
  }
  return shown;
}

/** The rows of an approval, in the web card's order of scopes. */
const SCOPES = (): Array<[scope: string, label: string]> => [
  ['once', tr('Allow once', '允许一次')],
  ['session', tr('Allow in this conversation', '在此会话中允许')],
  ['always', tr('Always allow in this project', '在此项目中始终允许')],
  ['always_path', tr('Always allow this path', '始终允许此路径')],
];
const DENY = () => tr('Deny', '拒绝');
/** The Worker's own choices of a yes-or-no question; the answer stays the Worker's word. */
const LABELS: Record<string, string> = { get 确认() { return tr('Confirm', '确认'); }, get 取消() { return tr('Cancel', '取消'); } };

export function QuestionPicker({
  client, decision: q, onResolve,
}: QuestionPickerProps): React.ReactElement {
  const colors = useColors();
  const simple = useSimpleView();
  const panelWidth = usePanelWidth();
  const termRows = useTerminalHeight();
  const [index, setIndex] = useState(0);
  const [picked, setPicked] = useState<Set<string>>(new Set());
  const [custom, setCustom] = useState('');
  const isApproval = q.kind === 'approval';
  // What cannot be allowed for longer is not offered: the Worker refuses it.
  const scopes = isApproval ? SCOPES().filter(([scope]) => (q.scopes ?? ['once']).includes(scope)) : [];
  const options = isApproval ? [...scopes.map(([, label]) => label), DENY()] : q.options;
  const canType = isApproval || q.allow_custom;
  // typing === true once the user enters free text, so arrows/Enter act
  // on the text line instead of the option list.
  const [typing, setTyping] = useState(q.allow_custom && options.length === 0);

  const submit = (answer: unknown): void => {
    client.send(replyAction(q, answer));
    onResolve(q.id);
  };
  const reject = (note?: string): void => {
    client.send(rejectAction(q, note));
    onResolve(q.id);
  };
  const submitText = (): void => {
    if (isApproval) reject(custom.trim());
    else submit(custom.trim());
  };

  const submitMultiOrCustom = (): void => {
    if (q.multi) {
      const arr = Array.from(picked);
      if (custom.trim()) arr.push(custom.trim());
      if (arr.length) submit(arr);
    } else if (custom.trim()) {
      submit(custom.trim());
    }
  };

  useInput((input, key) => {
    if (key.escape) return reject();

    // Free-text editing mode. Enter submits (single) or,
    // for multi, folds the text into the checked set on the shared
    // submit. Backspace edits; printable chars append.
    if (typing) {
      if (key.return) {
        if (q.multi) submitMultiOrCustom();
        else if (custom.trim()) submitText();
        return;
      }
      if (key.backspace || key.delete) return setCustom((c) => c.slice(0, -1));
      // Toggle back to the option list with up-arrow when text is empty.
      if (key.upArrow && custom.length === 0 && options.length > 0) {
        return setTyping(false);
      }
      if (input && !key.ctrl && !key.meta) {
        const t = input.replace(/[\x00-\x1f\x7f]/g, '');
        if (t) setCustom((c) => c + t);
      }
      return;
    }

    // Option-list navigation.
    const n = Math.max(1, options.length);
    if (key.upArrow) return setIndex((i) => (i - 1 + n) % n);
    if (key.downArrow) {
      // Past the last option, drop into the free-text line if allowed.
      if (index === n - 1 && canType) return setTyping(true);
      return setIndex((i) => (i + 1) % n);
    }
    if (q.multi && input === ' ') {
      const opt = options[index];
      if (opt === undefined) return;
      return setPicked((s) => {
        const next = new Set(s);
        next.has(opt) ? next.delete(opt) : next.add(opt);
        return next;
      });
    }
    if (key.return) {
      const opt = options[index];
      if (opt === undefined) return;
      if (isApproval) {
        const scope = scopes[index]?.[0];
        if (scope) submit(approve(scope)); else reject();
        return;
      }
      if (q.multi) submitMultiOrCustom();
      else submit(opt); // single / confirm — pick submits immediately
      return;
    }
    // Any printable key jumps into free text (when allowed).
    if (canType && input && !key.ctrl && !key.meta && input >= ' ') {
      setTyping(true);
      const t = input.replace(/[\x00-\x1f\x7f]/g, '');
      if (t) setCustom(t);
    }
  });

  const innerWidth = Math.max(12, panelWidth - 4);
  const cP = paint(colors.primary);
  const cPB = paintBold(colors.primary);
  const cM = paint(colors.muted);
  const cWarn = paint(colors.warning);
  const cRule = paint(colors.markdown.hr);

  const badge =
    q.kind === 'approval' ? tr('⚠ Approve tool', '⚠ 批准工具调用')
    : q.kind === 'confirm' ? tr('Confirm', '确认')
    : tr('Your input needed', '需要你输入');

  const lines: string[] = [];
  // A sub-agent's request names it beside the heading.
  const heading = fitCells(q.askedBy ? `${badge} · ${q.askedBy}` : badge, innerWidth, false);
  lines.push(q.kind === 'approval' ? cWarn(heading) : cPB(heading));
  lines.push(cRule('─'.repeat(innerWidth)));
  for (const l of wrapAnsi(isApproval ? approvalPrompt(q.prompt) : q.prompt, innerWidth, { hard: true, trim: false }).split('\n')) {
    lines.push(cPB(l));
  }
  // The simple view says first what allowing it means; the request follows whole.
  const meaning = isApproval && simple ? plainRequest(q.tool, tr) : '';
  if (meaning) {
    for (const l of wrapAnsi(meaning, innerWidth, { hard: true, trim: false }).split('\n')) lines.push(l);
  }
  if (q.detail || q.writeRoot) {
    const text = [q.detail, q.writeRoot && tr(`Allowing it in this conversation also lets it write to ${q.writeRoot}`, `在此会话中允许后，它也可以写入 ${q.writeRoot}`)].filter(Boolean).join('\n');
    const all = wrapAnsi(text, innerWidth, { hard: true, trim: false }).split('\n');
    // The choices stay on the screen, and what is left out is said.
    const room = Math.max(3, termRows - lines.length - Math.min(options.length, 5) - 8);
    const shown = all.length > room ? all.slice(0, room - 1) : all;
    for (const l of shown) lines.push(cM(l));
    if (shown.length < all.length) lines.push(cWarn(fitCells(tr(`… ${all.length - shown.length} more lines · enlarge the terminal to read them`, `… 另有 ${all.length - shown.length} 行 · 增大终端窗口可查看`), innerWidth, false)));
  }
  // approval danger summary: tool + structured key/value args, which the
  // Worker's detail already holds in full.
  const hasSummary = isApproval && !q.detail;
  const fullArgLines =
    hasSummary && q.args ? formatArgLines(q.args, innerWidth, 4) : [];
  const toolLineCount = hasSummary && q.tool ? 1 : 0;
  const minOptRows = options.length === 0 ? 0 : options.length <= 3 ? options.length : 5;
  const nonCompactNeed =
    lines.length +
    toolLineCount +
    fullArgLines.length +
    (options.length > 0 ? 1 : 0) +
    minOptRows +
    (canType ? 2 : 0) +
    2 /* blank+footer */ +
    4 /* border(2)+marginBottom+BottomBar */;
  const compactSpacers = nonCompactNeed > termRows;
  const postLines =
    (canType ? (compactSpacers ? 1 : 2) : 0) + (compactSpacers ? 1 : 2);

  if (hasSummary && (q.tool || q.args)) {
    if (q.tool) lines.push(cWarn(fitCells(`${tr('tool:', '工具：')} ${q.tool}`, innerWidth, false)));
    if (q.args) {
      let chosenArgs = fullArgLines;
      if (compactSpacers) {
        chosenArgs = [];
        for (const cap of [2, 1, 0]) {
          const candidate = cap > 0 ? formatArgLines(q.args, innerWidth, cap) : [];
          const remForOpts = termRows - (lines.length + candidate.length) - postLines - 4;
          const neededMin = options.length > 0 ? Math.min(options.length, 3) : 0;
          if (remForOpts >= neededMin || cap === 0) {
            chosenArgs = candidate;
            break;
          }
        }
      }
      for (const argLine of chosenArgs) {
        lines.push(cM(argLine));
      }
    }
  }
  if (options.length > 0 && !compactSpacers) lines.push('');

  const optBudget = Math.max(1, innerWidth - 2);
  const availOptRows = Math.max(1, termRows - lines.length - postLines - 4 /* border(2)+marginBottom+BottomBar */);
  let optStart = 0;
  let visibleOpts = options.length;
  let showAbove = false;
  let showBelow = false;
  if (options.length > availOptRows) {
    if (availOptRows >= 3) {
      visibleOpts = Math.min(options.length, availOptRows - 2);
      optStart = Math.max(0, Math.min(index - Math.floor(visibleOpts / 2), options.length - visibleOpts));
      showAbove = optStart > 0;
      showBelow = optStart + visibleOpts < options.length;
    } else {
      visibleOpts = Math.min(options.length, availOptRows);
      optStart = Math.max(0, Math.min(index - Math.floor(visibleOpts / 2), options.length - visibleOpts));
    }
  }
  const optAbove = optStart;
  const optBelow = Math.max(0, options.length - optStart - visibleOpts);
  if (showAbove && optAbove > 0) lines.push(cM(tr(`  ↑ ${optAbove} more`, `  ↑ 另有 ${optAbove} 项`)));
  for (let i = optStart; i < optStart + visibleOpts; i++) {
    const opt = LABELS[options[i]!] ?? options[i]!;
    const sel = !typing && i === index;
    const mark = q.multi ? (picked.has(options[i]!) ? '[x] ' : '[ ] ') : '';
    lines.push(sel
      ? paintSelectionRow(mark + opt, innerWidth, colors)
      : `  ${fitCells(mark + opt, optBudget, false)}`);
  }
  if (showBelow && optBelow > 0) lines.push(cM(tr(`  ↓ ${optBelow} more`, `  ↓ 另有 ${optBelow} 项`)));

  if (canType) {
    if (!compactSpacers) lines.push('');
    const prefix = isApproval ? tr('or deny, saying: ', '或拒绝并说明：') : options.length ? tr('or type: ', '或输入：') : tr('type: ', '输入：');
    const fixedPrefixW = 2 + stringWidth(prefix);
    const valBudget = Math.max(1, innerWidth - fixedPrefixW - (typing ? 1 : 0));
    if (typing) {
      const clipped = tailCells(custom, valBudget);
      const shown = `${clipped.prefix ? '…' : ''}${clipped.text}`;
      lines.push(`${cP('▌ ')}${cM(prefix)}${paint(colors.text)(shown)}${cP('█')}`);
    } else {
      const hintText = fitCells(tr('(start typing)', '（开始输入）'), Math.max(1, innerWidth - fixedPrefixW), false);
      lines.push(`  ${cM(prefix)}${cM(hintText)}`);
    }
  }

  if (!compactSpacers) lines.push('');
  const footerFull = q.multi
    ? tr('space toggle · ↑↓ move · enter submit · esc reject', 'space 勾选 · ↑↓ 移动 · enter 提交 · esc 拒绝')
    : isApproval
    ? tr('↑↓ choose · enter answer · type to deny with a note · esc deny', '↑↓ 选择 · enter 回答 · 输入文字可附说明拒绝 · esc 拒绝')
    : q.allow_custom
    ? tr('↑↓ choose · type for free text · enter submit · esc reject', '↑↓ 选择 · 输入自由文本 · enter 提交 · esc 拒绝')
    : tr('↑↓ choose · enter submit · esc reject', '↑↓ 选择 · enter 提交 · esc 拒绝');
  const footer = stringWidth(footerFull) <= innerWidth
    ? footerFull
    : (q.multi ? 'space · ↑↓ · enter · esc' : tr('↑↓ · type · enter · esc', '↑↓ · 输入 · enter · esc'));
  lines.push(cM(fitCells(footer, innerWidth, false)));

  return (
    <Box
      flexDirection="column"
      borderStyle="round"
      borderColor={q.kind === 'approval' ? colors.warning : colors.primary}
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

/** Router entry — renders the queue head. kind="form" goes to the
 *  multi-field FormPicker; ask/confirm/approval to QuestionPicker. */
export function buildQuestionPicker(
  client: Answering,
  decision: PendingDecision | undefined,
  onResolve: (id: string) => void,
): React.ReactElement | null {
  if (!decision) return null;
  if (decision.kind === 'form') {
    return (
      <FormPicker
        key={decision.id}
        client={client}
        decision={decision}
        onResolve={onResolve}
      />
    );
  }
  if (decision.kind === 'secure_input') {
    return (
      <SecureFormPicker
        key={decision.id}
        client={client}
        decision={decision}
        onResolve={onResolve}
      />
    );
  }
  if (decision.kind === 'ask_many') {
    return (
      <MultiAskPicker
        key={decision.id}
        client={client}
        decision={decision}
        onResolve={onResolve}
      />
    );
  }
  return (
    <QuestionPicker
      key={decision.id}
      client={client}
      decision={decision}
      onResolve={onResolve}
    />
  );
}
