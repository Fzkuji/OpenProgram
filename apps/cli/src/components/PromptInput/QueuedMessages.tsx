import React from 'react';
import { Box, Text } from '../../runtime/index';
import { useColors } from '../../theme/ThemeProvider.js';
import { previewLine, type QueuedMessage } from '../../utils/messageQueue.js';
import { tr } from '../../i18n.js';

/**
 * The messages waiting for the running turn, one dim row each above the
 * input (Codex's `↳` preview). The selected row, while ↑ has moved into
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
        const { line, more } = previewLine(q.text);
        const active = selected === i;
        return (
          <Box key={q.id} backgroundColor={active ? colors.surface.selectionBg : undefined}>
            <Box flexShrink={0}>
              <Text color={active ? colors.accent : colors.border} backgroundColor={active ? colors.surface.selectionBg : undefined}>
                {active ? '› ' : '↳ '}
              </Text>
            </Box>
            <Box flexShrink={1}>
              <Text color={active ? colors.text : colors.muted} backgroundColor={active ? colors.surface.selectionBg : undefined} bold={active} wrap="truncate-end">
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
        );
      })}
    </Box>
  );
};
