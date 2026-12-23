import React from 'react';
import { Box, Text } from '../../runtime/index';
import { useColors } from '../../theme/ThemeProvider.js';
import { previewLine, type QueuedMessage } from '../../utils/messageQueue.js';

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
                {q.delivery === 'unconfirmed' ? 'Delivery unconfirmed · '
                  : q.delivery === 'conflict' ? 'Request conflict · edit to send · '
                  : q.delivery === 'unassigned' ? 'Original branch unknown · edit to send · '
                  : q.delivery ? 'Not sent · ' : ''}
                {line || ' '}
              </Text>
            </Box>
            {more > 0 ? (
              <Box flexShrink={0}>
                <Text color={colors.border} backgroundColor={active ? colors.surface.selectionBg : undefined}>
                  {` +${more} line${more === 1 ? '' : 's'}`}
                </Text>
              </Box>
            ) : null}
          </Box>
        );
      })}
    </Box>
  );
};
