import React from 'react';
import { Box, Text } from '../runtime/index';
import { useColors } from '../theme/ThemeProvider.js';
import { fitCells } from '../theme/paint.js';
import { usePanelWidth } from '../utils/useTerminalWidth.js';
import type { ChannelActivity } from '../screens/repl/types.js';

import { stringWidth } from '../runtime/ink/stringWidth.js';
import { getGraphemeSegmenter } from '../runtime/utils/intl.js';

export interface ChannelActivityFeedProps {
  activities: Record<string, ChannelActivity>;
  currentConvId?: string;
}

const MAX_ROWS = 3;
const STALE_MS = 30_000;

function tailCells(text: string, maxCells: number): string {
  if (stringWidth(text) <= maxCells) return text;
  const segs = Array.from(getGraphemeSegmenter().segment(text), (s) => s.segment);
  let used = 0;
  const kept: string[] = [];
  for (let i = segs.length - 1; i >= 0; i--) {
    const w = Math.max(0, stringWidth(segs[i]!));
    if (used + w > Math.max(1, maxCells - 1)) break;
    kept.push(segs[i]!);
    used += w;
  }
  return `…${kept.reverse().join('')}`;
}

function formatRow(a: ChannelActivity, width: number): {
  prefix: string;
  body: string;
  streaming: boolean;
} {
  const src = a.source ?? 'channel';
  const peer = a.peerDisplay ? `:${a.peerDisplay}` : '';
  const tail = a.streaming
    ? (a.streamingText || '').replace(/\s+/g, ' ')
    : (a.finalText ?? a.streamingText ?? '').replace(/\s+/g, ' ');
  const prefix = `${a.streaming ? '◐' : '✓'} ${src}${peer}`;
  const userPart = a.userText ? ` « ${a.userText.replace(/\s+/g, ' ')}` : '';
  const replyPart = tail ? ` » ${tail}` : '';
  const body = `${userPart}${replyPart}`;
  const budget = Math.max(10, width - stringWidth(prefix) - 6);
  return { prefix, body: tailCells(body, budget), streaming: a.streaming };
}

export const ChannelActivityFeed: React.FC<ChannelActivityFeedProps> = ({
  activities,
  currentConvId,
}) => {
  const colors = useColors();
  const width = usePanelWidth();

  const rows = Object.values(activities)
    .filter((a) => a.convId !== currentConvId)
    .filter((a) => a.streaming || Date.now() - a.lastUpdate < STALE_MS)
    .sort((x, y) => y.lastUpdate - x.lastUpdate)
    .slice(0, MAX_ROWS);

  if (rows.length === 0) return null;
  const anyStreaming = rows.some((r) => r.streaming);

  return (
    <Box
      flexDirection="column"
      width={width}
      backgroundColor={colors.surface.subtle}
      borderStyle="single"
      borderLeft
      borderTop={false}
      borderRight={false}
      borderBottom={false}
      borderLeftColor={anyStreaming ? colors.warning : colors.border}
      paddingX={1}
      flexShrink={0}
    >
      {rows.map((a) => {
        const r = formatRow(a, width);
        const prefixMax = Math.max(8, Math.floor((width - 4) * 0.5));
        const rawClipped = fitCells(r.prefix, prefixMax, false);
        const clippedPrefix =
          rawClipped.endsWith('…') && r.body.startsWith('…')
            ? `${fitCells(r.prefix, Math.max(7, prefixMax - 1), false)} `
            : rawClipped;
        return (
          <Box key={a.convId} flexDirection="row">
            <Box flexShrink={0}>
              <Text color={r.streaming ? colors.warning : colors.success} backgroundColor={colors.surface.subtle}>
                {clippedPrefix}
              </Text>
            </Box>
            <Box flexShrink={1}>
              <Text color={colors.muted} backgroundColor={colors.surface.subtle} wrap="truncate-end">{r.body}</Text>
            </Box>
          </Box>
        );
      })}
    </Box>
  );
};
