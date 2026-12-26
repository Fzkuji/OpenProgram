/**
 * /btw: questions beside the conversation and their answers, in the input's
 * place. The transcript above goes on; Ctrl+C still stops its turn, and Esc
 * here only closes the panel.
 */
import React, { useEffect, useMemo, useState } from 'react';
import { Box, RawAnsi, Text, useDeclaredCursor, useInput } from '../runtime/index';
import { stringWidth } from '../runtime/ink/stringWidth.js';
import { wrapAnsi } from '../runtime/ink/wrapAnsi.js';
import type { SideQuestion } from '../screens/repl/useSideQuestions.js';
import { useColors } from '../theme/ThemeProvider.js';
import { fitCells, paint, paintBold, tailCells } from '../theme/paint.js';
import { renderMarkdown } from '../utils/markdown.js';
import { usePanelWidth, useTerminalHeight } from '../utils/useTerminalWidth.js';
import { tr } from '../i18n.js';

const HINT = () => tr('enter ask · ↑↓ scroll · ctrl+y copy the answer · ctrl+l clear · esc close', 'enter 提问 · ↑↓ 滚动 · ctrl+y 复制回答 · ctrl+l 清除 · esc 关闭');
const SHORT_HINT = () => tr('↑↓ · ctrl+y copy · esc', '↑↓ · ctrl+y 复制 · esc');
const WAITING_HINT = () => tr('ctrl+x stop · ↑↓ scroll · esc close', 'ctrl+x 停止 · ↑↓ 滚动 · esc 关闭');
const FAILED_HINT = () => tr('ctrl+r ask again · ', 'ctrl+r 重新提问 · ');

export function SideQuestionPanel({ asked, initialDraft = '', onDraft, onAsk, onCopy, onClear, onClose, onStop, onAskAgain }: {
  asked: SideQuestion[]; initialDraft?: string; onDraft?: (text: string) => void;
  onAsk: (text: string) => boolean; onCopy: (answer: string) => void; onClear: () => void; onClose: () => void;
  onStop: () => void; onAskAgain: () => void;
}) {
  const colors = useColors();
  const width = usePanelWidth();
  const height = useTerminalHeight();
  const [draft, setDraft] = useState(initialDraft);
  useEffect(() => { onDraft?.(draft); }, [draft]); // eslint-disable-line react-hooks/exhaustive-deps
  /** Lines scrolled up from the end. */
  const [up, setUp] = useState(0);
  const innerWidth = Math.max(12, width - 4);
  const waiting = asked.some((row) => !row.answer && !row.error);

  const lines = useMemo(() => asked.flatMap((row, i) => [
    ...(i ? [''] : []),
    ...wrapAnsi(row.question, innerWidth - 2, { hard: true, trim: false }).split('\n')
      .map((line, at) => paintBold(colors.user.glyph)(`${at ? '  ' : '? '}${line}`)),
    ...(row.answer ? wrapAnsi(renderMarkdown(row.answer).trimEnd(), innerWidth, { hard: true, trim: false }).split('\n')
      .concat(row.model ? paint(colors.muted)(fitCells(row.model.slice(row.model.indexOf('/') + 1), innerWidth, false)) : [])
      : row.error ? wrapAnsi(row.error, innerWidth, { hard: true }).split('\n').map(paint(colors.error))
      : [paint(colors.muted)(tr('Answering…', '正在回答…'))]),
  ]), [asked, innerWidth, colors]);
  // Half the screen, so that the running turn stays in sight above it.
  const room = Math.max(3, Math.floor(height / 2) - 6);
  const most = Math.max(0, lines.length - room);
  const from = Math.max(0, most - Math.min(up, most));
  const shown = lines.slice(from, from + room);

  useInput((input, key) => {
    if (key.escape) return onClose();
    if (key.return) {
      if (!draft.trim() || waiting) return;
      if (onAsk(draft)) { setDraft(''); setUp(0); }
      return;
    }
    if (key.upArrow) return setUp((n) => Math.min(most, n + 1));
    if (key.downArrow) return setUp((n) => Math.max(0, Math.min(most, n) - 1));
    if (key.ctrl && input === 'x') return onStop();
    if (key.ctrl && input === 'r') { onAskAgain(); setUp(0); return; }
    if (key.ctrl && input === 'l') { onClear(); setUp(0); return; }
    if (key.ctrl && input === 'y') {
      const answer = asked.findLast((row) => row.answer)?.answer;
      if (answer) onCopy(answer);
      return;
    }
    if (key.backspace || key.delete) return setDraft((text) => Array.from(text).slice(0, -1).join(''));
    if (input && !key.ctrl && !key.meta) {
      const typed = input.replace(/[\u0000-\u001f\u007f]+/g, ' ');
      if (typed) setDraft((text) => text + typed);
    }
  });

  const bg = colors.surface.subtle;
  const clipped = tailCells(draft, Math.max(4, innerWidth - 3));
  const placeholder = draft ? '' : waiting ? tr('Waiting for the answer…', '正在等待回答…') : asked.length ? tr('Ask a follow-up…', '继续提问…') : tr('Ask about this conversation…', '就此对话提问…');
  const cursor = useDeclaredCursor({ line: 0, column: 2 + (clipped.prefix ? 1 : 0) + stringWidth(clipped.text), active: true });
  const [long, short] = waiting ? [WAITING_HINT(), tr('ctrl+x stop · esc', 'ctrl+x 停止 · esc')]
    : asked.at(-1)?.error ? [FAILED_HINT() + HINT(), tr('ctrl+r ask again · esc', 'ctrl+r 重新提问 · esc')] : [HINT(), SHORT_HINT()];
  const hint = innerWidth >= stringWidth(long) ? long : short;
  return (
    <Box
      flexDirection="column" borderStyle="round" borderColor={colors.primary} backgroundColor={bg}
      paddingX={1} marginBottom={1} width={width} flexShrink={0}
    >
      <Text wrap="truncate-end" backgroundColor={bg}>
        <Text bold color={colors.primary} backgroundColor={bg}>{tr('Side question', '附带问题')}</Text>
        <Text color={colors.muted} backgroundColor={bg}>{tr('  not part of the conversation; the running turn does not see it', ' 不属于对话；运行中的任务看不到它')}</Text>
      </Text>
      {from > 0 ? <Text color={colors.muted} backgroundColor={bg}>{tr(`↑ ${from} more`, `↑ 另有 ${from} 行`)}</Text> : null}
      {shown.length ? <RawAnsi lines={shown} width={innerWidth} /> : null}
      {from + room < lines.length ? <Text color={colors.muted} backgroundColor={bg}>{tr(`↓ ${lines.length - from - room} more`, `↓ 另有 ${lines.length - from - room} 行`)}</Text> : null}
      <Box ref={cursor}>
        <Text color={colors.primary} backgroundColor={bg}>{'> '}</Text>
        {clipped.prefix ? <Text color={colors.border} backgroundColor={bg}>…</Text> : null}
        <Text color={colors.text} backgroundColor={bg}>{clipped.text}</Text>
        <Text color={colors.primary} backgroundColor={bg}>█</Text>
        {placeholder ? <Text color={colors.muted} backgroundColor={bg}>{placeholder}</Text> : null}
      </Box>
      <Text color={colors.muted} backgroundColor={bg}>{fitCells(hint, innerWidth, false)}</Text>
    </Box>
  );
}
