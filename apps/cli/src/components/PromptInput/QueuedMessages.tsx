import React from 'react';
import { Box, Text } from '../../runtime/index';
import { useColors } from '../../theme/ThemeProvider.js';
import { previewLine, type QueuedMessage } from '../../utils/messageQueue.js';
import { extractAttachmentMentions } from '../../../../web/lib/chat/send/attachment-marker.ts';
import { dateText } from '../../../../web/lib/i18n/format.ts';
import type { WaitingMessage } from '../../ws/wire.generated.js';
import { tr } from '../../i18n.js';

/** What a message the Worker keeps waits for, when that is not only the running turn. */
function waitingLabel({ state, waits_for, until }: WaitingMessage): string {
  if (state === 'held') return tr('Not sent · ', '未发送 · ');
  if (state === 'into_turn') return tr('This turn · ', '插入当前轮 · ');
  if (waits_for === 'limit') {
    const time = until && dateText(tr, until, 'dayTime');
    return time ? tr(`Usage limit until ${time} · `, `用量限制至 ${time} · `) : tr('Usage limit · ', '用量限制 · ');
  }
  if (waits_for === 'archived') return tr('Conversation archived · ', '对话已归档 · ');
  return '';
}

/** Why the Worker does not start a message by itself. */
const heldNote = ({ state, code, note }: WaitingMessage): string => (state !== 'held' ? '' : note
  || (code === 'stopped' ? tr('The turn was stopped before it read this message.', '这一轮在读取这条消息之前已停止。') : tr('It is held back and does not start by itself.', '已暂缓，不会自行开始。')));

/** The files of a stored message by their names. */
const withFileNames = (text: string): string => extractAttachmentMentions(text, true).mentions
  .reduce((shown, { raw, filename }) => (raw ? shown.replace(raw, () => `[${filename}]`) : shown), text);

/**
 * The messages that wait for their turn, one dim row each above the
 * input (Codex's `↳` preview); one that is held has its reason below it. The selected row, while ↑ has moved into
 * the queue, takes the accent colour.
 */
export const QueuedMessages: React.FC<{
  queued: QueuedMessage[];
  selected: number | null;
  width: number;
}> = ({ queued, selected, width }) => {
  const colors = useColors();
  if (!queued.length) return null;
  return (
    <Box flexDirection="column" width={width} paddingX={1} flexShrink={0}>
      {queued.map((q, i) => {
        const { line, more } = previewLine(q.waiting ? withFileNames(q.waiting.text) : q.text);
        const note = q.waiting && heldNote(q.waiting);
        const active = selected === i;
        return (
          <Box key={q.id} flexDirection="column" flexShrink={0}>
          <Box backgroundColor={active ? colors.surface.selectionBg : undefined}>
            <Box flexShrink={0}>
              <Text color={active ? colors.accent : colors.border} backgroundColor={active ? colors.surface.selectionBg : undefined}>
                {active ? '› ' : '↳ '}
              </Text>
            </Box>
            <Box flexShrink={1}>
              <Text color={active ? colors.text : colors.muted} backgroundColor={active ? colors.surface.selectionBg : undefined} bold={active} wrap="truncate-end">
                {q.waiting ? waitingLabel(q.waiting) : ''}
                {q.delivery === 'unconfirmed' ? tr('Delivery unconfirmed · ', '发送未得到确认 · ')
                  : q.delivery === 'conflict' ? tr('Request conflict · edit to send · ', '请求冲突 · 编辑后发送 · ')
                  : q.delivery === 'unassigned' ? tr('Original branch unknown · edit to send · ', '原分支未知 · 编辑后发送 · ')
                  : q.delivery ? tr('Not sent · ', '未发送 · ') : ''}
                {q.compare ? tr(`To ${q.compare.columns.length} models · `, `发给 ${q.compare.columns.length} 个模型 · `) : ''}
                {line || ' '}
              </Text>
            </Box>
            {more > 0 ? (
              <Box flexShrink={0}>
                <Text color={colors.border} backgroundColor={active ? colors.surface.selectionBg : undefined}>
                  {tr(` +${more} line${more === 1 ? '' : 's'}`, ` +${more} 行`)}
                </Text>
              </Box>
            ) : null}
          </Box>
          {note ? <Text color={colors.muted} wrap="truncate-end">{`  ${note}`}</Text> : null}
          </Box>
        );
      })}
    </Box>
  );
};
