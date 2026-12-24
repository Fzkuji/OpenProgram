/** What the panels that take the input's place share: a note with nothing to choose, and the way back. */
import React from 'react';
import { Box, Text, useInput } from '../../../runtime/index';
import { useColors } from '../../../theme/ThemeProvider.js';
import { usePanelWidth } from '../../../utils/useTerminalWidth.js';
import type { BackendClient } from '../../../ws/client.js';

export interface PanelProps {
  client: BackendClient;
  sessionId?: string;
  /** Write a line of the terminal itself into the transcript. */
  say: (text: string) => void;
  close: () => void;
}

/** A panel that loads, failed or has nothing. Esc and Enter close it. */
export function PanelNote({ title, lines, tone = 'muted', onClose }: {
  title: string; lines: string[]; tone?: 'muted' | 'error'; onClose: () => void;
}) {
  const colors = useColors();
  const width = usePanelWidth();
  useInput((_input, key) => { if (key.escape || key.return) onClose(); });
  const bg = colors.surface.subtle;
  return (
    <Box
      flexDirection="column" borderStyle="round" borderColor={colors.primary} backgroundColor={bg}
      paddingX={1} marginBottom={1} width={width} flexShrink={0}
    >
      <Text bold color={colors.primary} backgroundColor={bg} wrap="truncate-end">{title}</Text>
      {lines.map((line, i) => (
        <Text key={i} color={tone === 'error' ? colors.error : colors.muted} backgroundColor={bg} wrap="wrap">{line}</Text>
      ))}
      <Text color={colors.muted} backgroundColor={bg}>esc close</Text>
    </Box>
  );
}

/** `3s`, `12m`, `2h 5m`. */
export function elapsedText(startedAt: number, now: number): string {
  const seconds = Math.max(0, Math.round(now - startedAt));
  if (seconds < 60) return `${seconds}s`;
  const minutes = Math.floor(seconds / 60);
  return minutes < 60 ? `${minutes}m` : `${Math.floor(minutes / 60)}h ${minutes % 60}m`;
}
