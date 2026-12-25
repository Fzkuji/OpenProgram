import React, { createContext, useContext, useEffect, useState } from 'react';
import { Box, Text } from '../../runtime/index';
import { useColors } from '../../theme/ThemeProvider.js';
import type { ColorTheme } from '../../theme/themes.js';
import { useKeybindings } from '../../keybindings/KeybindingsContext.js';
import { callWords } from '../../../../web/lib/chat/transcript/model/call-state.ts';
import type { ToolCall } from '../Turn.js';
import { DiffRowView } from './DiffRowView.js';
import { toolView, type Tone, type ViewLine } from './toolView.js';

/** Whether tool output shows whole (the expand key toggles it for the
 *  whole transcript, as Pi's `app.tools.expand` does). */
export const ToolExpansionContext = createContext(false);

const RUNNING_FRAMES = ['⠋', '⠙', '⠹', '⠸', '⠼', '⠴', '⠦', '⠧', '⠇', '⠏'];

const toneColor = (tone: Tone, colors: ColorTheme) => {
  switch (tone) {
    case 'error':
    case 'remove': return colors.error;
    case 'add': return colors.success;
    case 'active': return colors.tool.running;
    case 'text': return colors.text;
    default: return colors.muted;
  }
};

const ProgressMeter: React.FC<{ done: number; total: number; width?: number }> = ({
  done,
  total,
  width = 6,
}) => {
  const colors = useColors();
  const safeTotal = Math.max(1, total);
  const filled = Math.max(0, Math.min(width, Math.round((done / safeTotal) * width)));
  const empty = width - filled;
  return (
    <Box marginLeft={1} flexShrink={0}>
      {filled > 0 ? <Text color={colors.success}>{'▓'.repeat(filled)}</Text> : null}
      {empty > 0 ? <Text color={colors.border}>{'░'.repeat(empty)}</Text> : null}
    </Box>
  );
};

const Line: React.FC<{ line: ViewLine; first: boolean }> = ({ line, first }) => {
  const colors = useColors();
  const gutter = <Text color={colors.border}>{first ? '⎿ ' : '  '}</Text>;
  if (line.kind === 'text') {
    return (
      <Box>
        <Box flexShrink={0}>{gutter}</Box>
        <Box flexShrink={1}>
          {line.bold ? (
            <Text color={toneColor(line.tone, colors)} bold strikethrough={line.strike} wrap="truncate-end">
              {line.text || ' '}
            </Text>
          ) : (
            <Text color={toneColor(line.tone, colors)} strikethrough={line.strike} wrap="truncate-end">
              {line.text || ' '}
            </Text>
          )}
        </Box>
        {line.diffStats && (line.diffStats.added > 0 || line.diffStats.removed > 0) ? (
          <Box marginLeft={1} flexShrink={0}>
            {line.diffStats.added > 0 ? <Text color={colors.diff.addedFg}>{`+${line.diffStats.added}`}</Text> : null}
            {line.diffStats.added > 0 && line.diffStats.removed > 0 ? <Text> </Text> : null}
            {line.diffStats.removed > 0 ? <Text color={colors.diff.removedFg}>{`-${line.diffStats.removed}`}</Text> : null}
          </Box>
        ) : null}
        {line.progress ? (
          <ProgressMeter done={line.progress.done} total={line.progress.total} />
        ) : null}
      </Box>
    );
  }
  return <DiffRowView row={line.row} numberWidth={line.numberWidth} gutter={gutter} />;
};

export const ToolRow: React.FC<{ call: ToolCall }> = ({ call }) => {
  const colors = useColors();
  const expanded = useContext(ToolExpansionContext);
  const { label } = useKeybindings();
  const [frame, setFrame] = useState(0);
  const running = call.state === 'running';
  const { tone, heading } = callWords(call);

  useEffect(() => {
    if (!running) return;
    const t = setInterval(() => setFrame((f) => (f + 1) % RUNNING_FRAMES.length), 100);
    return () => clearInterval(t);
  }, [running]);

  const view = toolView(call, { expanded, expandKey: label('app.toolsExpand') });
  const glyph = running ? RUNNING_FRAMES[frame]! : tone === 'error' ? '✗' : '●';
  const glyphColor =
    running ? colors.tool.running
    : tone === 'error' ? colors.tool.error
    : heading ? colors.muted
    : colors.tool.done;
  return (
    <Box flexDirection="column" paddingLeft={2}>
      <Box>
        <Box flexShrink={0}>
          <Text color={glyphColor}>{glyph} </Text>
          <Text color={colors.text} bold>{view.name}</Text>
        </Box>
        {view.arg ? (
          <Box flexShrink={1}>
            <Text color={colors.muted} wrap="truncate-end">({view.arg.replace(/\s*\n\s*/g, ' ')})</Text>
          </Box>
        ) : null}
        {view.duration ? (
          <Box flexShrink={0}>
            <Text color={colors.muted}> ({view.duration})</Text>
          </Box>
        ) : null}
      </Box>
      {view.lines.length ? (
        <Box flexDirection="column" paddingLeft={2}>
          {view.lines.map((line, i) => <Line key={i} line={line} first={i === 0} />)}
        </Box>
      ) : null}
    </Box>
  );
};
