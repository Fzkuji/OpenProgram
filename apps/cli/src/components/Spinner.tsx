import React, { useEffect, useState } from 'react';
import { Box, Text } from '../runtime/index';
import { useColors } from '../theme/ThemeProvider.js';
import { usePanelWidth } from '../utils/useTerminalWidth.js';
import { ShimmerText } from './ShimmerText.js';

const FRAMES = ['⠋', '⠙', '⠹', '⠸', '⠼', '⠴', '⠦', '⠧', '⠇', '⠏'];

export interface SpinnerProps {
  /** What the agent is currently doing. */
  verb: string;
  /** Optional secondary line — usually the tool input or token preview. */
  detail?: string;
  /** Elapsed seconds since the turn started. */
  elapsed?: number;
}

export const Spinner: React.FC<SpinnerProps> = ({ verb, detail, elapsed }) => {
  const colors = useColors();
  const width = usePanelWidth();
  const [frame, setFrame] = useState(0);
  useEffect(() => {
    const t = setInterval(() => setFrame((f) => f + 1), 80);
    return () => clearInterval(t);
  }, []);

  return (
    <Box paddingX={1} width={width} flexShrink={0}>
      <Box flexShrink={0}>
        <Text color={colors.primary}>{FRAMES[frame % FRAMES.length]} </Text>
        <ShimmerText text={verb} phase={frame} />
        {typeof elapsed === 'number' ? (
          <Text color={colors.muted}> ({elapsed.toFixed(0)}s)</Text>
        ) : null}
      </Box>
      {detail ? (
        <>
          <Box flexShrink={0}>
            <Text color={colors.border}> · </Text>
          </Box>
          <Box flexShrink={1}>
            <Text color={colors.muted} wrap="truncate-end">{detail}</Text>
          </Box>
        </>
      ) : null}
    </Box>
  );
};
