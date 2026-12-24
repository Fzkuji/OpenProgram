import React from 'react';
import { Box, Text } from '../runtime/index';
import { useColors } from '../theme/ThemeProvider.js';
import { usePanelWidth } from '../utils/useTerminalWidth.js';

/** One line above the input about the conversation shown, with the command that acts on it. */
export function StatusLine({ text }: { text: string }) {
  const colors = useColors();
  const width = usePanelWidth();
  return (
    <Box
      width={width} flexShrink={0} paddingX={1} backgroundColor={colors.surface.subtle}
      borderStyle="single" borderLeft borderTop={false} borderRight={false} borderBottom={false} borderLeftColor={colors.warning}
    >
      <Text color={colors.warning} backgroundColor={colors.surface.subtle} wrap="wrap">{text}</Text>
    </Box>
  );
}
