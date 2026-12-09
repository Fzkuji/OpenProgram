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
 *   - approval (kind)            → a danger summary (tool + args) above
 *                                  the allow / reject options
 *   - Esc / reject               → question_reject
 *
 * Wire (matches the web contract, ws/client.ts):
 *   submit → { action: 'question_reply', id, answer }   (string | string[])
 *   reject → { action: 'question_reject', id }
 * The queue head is popped optimistically (onResolve) so the next
 * decision surfaces without waiting for the backend's question.replied
 * broadcast.
 */
import React, { useState } from 'react';
import { Box, RawAnsi, useInput } from '../../../runtime/index';
import { stringWidth } from '../../../runtime/ink/stringWidth.js';
import { wrapAnsi } from '../../../runtime/ink/wrapAnsi.js';
import { useColors } from '../../../theme/ThemeProvider.js';
import { fitCells, paint, paintBold, paintSelectionRow, tailCells } from '../../../theme/paint.js';
import { usePanelWidth, useTerminalHeight } from '../../../utils/useTerminalWidth.js';
import type { BackendClient } from '../../../ws/client.js';
import type { PendingDecision } from '../types.js';
import { replyAction, rejectAction } from '../questionDecision.js';
import { FormPicker } from './form.js';
import { MultiAskPicker } from './multi-ask.js';

interface QuestionPickerProps {
  client: BackendClient;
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
    shown.push(`  … +${entries.length - cap} more arg${entries.length - cap === 1 ? '' : 's'}`);
  }
  return shown;
}

// Synthetic approval row: sends the server's approve option with
// scope='always', which persists a project-level allow rule for the tool
// (same as the web's 总是允许 button). Display-only string — the wire
// answer is always q.options[0].
const ALWAYS_ALLOW = 'always allow this tool (project rule)';

export function QuestionPicker({
  client, decision: q, onResolve,
}: QuestionPickerProps): React.ReactElement {
  const colors = useColors();
  const panelWidth = usePanelWidth();
  const termRows = useTerminalHeight();
  const [index, setIndex] = useState(0);
  const [picked, setPicked] = useState<Set<string>>(new Set());
  const [custom, setCustom] = useState('');
  // Approval cards get the extra always-allow row after the approve
  // option; everything below operates on this display list.
  const options =
    q.kind === 'approval' && q.options.length >= 1
      ? [q.options[0]!, ALWAYS_ALLOW, ...q.options.slice(1)]
      : q.options;
  // typing === true once the user enters free text, so arrows/Enter act
  // on the text line instead of the option list.
  const [typing, setTyping] = useState(q.allow_custom && options.length === 0);

  const submit = (answer: string | string[]): void => {
    client.send(replyAction(q, answer));
    onResolve(q.id);
  };
  const submitAlwaysAllow = (): void => {
    client.send(replyAction(q, { answer: q.options[0]!, scope: 'always' }));
    onResolve(q.id);
  };
  const reject = (): void => {
    client.send(rejectAction(q));
    onResolve(q.id);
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

    // Free-text editing mode (allow_custom). Enter submits (single) or,
    // for multi, folds the text into the checked set on the shared
    // submit. Backspace edits; printable chars append.
    if (typing) {
      if (key.return) {
        if (q.multi) submitMultiOrCustom();
        else if (custom.trim()) submit(custom.trim());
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
      if (index === n - 1 && q.allow_custom) return setTyping(true);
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
      if (opt === ALWAYS_ALLOW) return submitAlwaysAllow();
      if (q.multi) submitMultiOrCustom();
      else submit(opt); // single / confirm — pick submits immediately
      return;
    }
    // Any printable key jumps into free text (when allowed).
    if (q.allow_custom && input && !key.ctrl && !key.meta && input >= ' ') {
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
    q.kind === 'approval' ? '⚠ Approve tool'
    : q.kind === 'confirm' ? 'Confirm'
    : 'Your input needed';

  const lines: string[] = [];
  // A sub-agent's request names it beside the heading.
  const heading = fitCells(q.askedBy ? `${badge} · ${q.askedBy}` : badge, innerWidth, false);
  lines.push(q.kind === 'approval' ? cWarn(heading) : cPB(heading));
  lines.push(cRule('─'.repeat(innerWidth)));
  for (const l of wrapAnsi(q.prompt, innerWidth, { hard: true, trim: false }).split('\n')) {
    lines.push(cPB(l));
  }
  if (q.detail) {
    for (const l of wrapAnsi(q.detail, innerWidth, { hard: true, trim: false }).split('\n')) {
      lines.push(cM(l));
    }
  }
  // approval danger summary: tool + structured key/value args.
  const fullArgLines =
    q.kind === 'approval' && q.args ? formatArgLines(q.args, innerWidth, 4) : [];
  const toolLineCount = q.kind === 'approval' && q.tool ? 1 : 0;
  const minOptRows = options.length === 0 ? 0 : options.length <= 3 ? options.length : 5;
  const nonCompactNeed =
    lines.length +
    toolLineCount +
    fullArgLines.length +
    (options.length > 0 ? 1 : 0) +
    minOptRows +
    (q.allow_custom ? 2 : 0) +
    2 /* blank+footer */ +
    4 /* border(2)+marginBottom+BottomBar */;
  const compactSpacers = nonCompactNeed > termRows;
  const postLines =
    (q.allow_custom ? (compactSpacers ? 1 : 2) : 0) + (compactSpacers ? 1 : 2);

  if (q.kind === 'approval' && (q.tool || q.args)) {
    if (q.tool) lines.push(cWarn(fitCells(`tool: ${q.tool}`, innerWidth, false)));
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
  if (showAbove && optAbove > 0) lines.push(cM(`  ↑ ${optAbove} more`));
  for (let i = optStart; i < optStart + visibleOpts; i++) {
    const opt = options[i]!;
    const sel = !typing && i === index;
    const mark = q.multi ? (picked.has(opt) ? '[x] ' : '[ ] ') : '';
    lines.push(sel
      ? paintSelectionRow(mark + opt, innerWidth, colors)
      : `  ${fitCells(mark + opt, optBudget, false)}`);
  }
  if (showBelow && optBelow > 0) lines.push(cM(`  ↓ ${optBelow} more`));

  if (q.allow_custom) {
    if (!compactSpacers) lines.push('');
    const prefix = options.length ? 'or type: ' : 'type: ';
    const fixedPrefixW = 2 + stringWidth(prefix);
    const valBudget = Math.max(1, innerWidth - fixedPrefixW - (typing ? 1 : 0));
    if (typing) {
      const clipped = tailCells(custom, valBudget);
      const shown = `${clipped.prefix ? '…' : ''}${clipped.text}`;
      lines.push(`${cP('▌ ')}${cM(prefix)}${paint(colors.text)(shown)}${cP('█')}`);
    } else {
      const hintText = fitCells('(start typing)', Math.max(1, innerWidth - fixedPrefixW), false);
      lines.push(`  ${cM(prefix)}${cM(hintText)}`);
    }
  }

  if (!compactSpacers) lines.push('');
  const footerFull = q.multi
    ? 'space toggle · ↑↓ move · enter submit · esc reject'
    : q.allow_custom
    ? '↑↓ choose · type for free text · enter submit · esc reject'
    : '↑↓ choose · enter submit · esc reject';
  const footer = stringWidth(footerFull) <= innerWidth
    ? footerFull
    : (q.multi ? 'space · ↑↓ · enter · esc' : '↑↓ · type · enter · esc');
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
  client: BackendClient,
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
