import React from 'react';
import { Box, Text } from '../../runtime/index';
import { useColors } from '../../theme/ThemeProvider.js';
import type { DiffRow } from './diff.js';

export interface DiffRowViewProps {
  row: DiffRow;
  numberWidth: number;
  /** Optional outer tree gutter (`⎿ ` / `  `) kept outside the diff tint. */
  gutter?: React.ReactNode;
}

/**
 * Shared single-row diff renderer used by ToolRow (edit/patch/write) and
 * Turn's DiffSystemBlock (`/diff`). Renders line numbers inside a noSelect
 * region and highlights intra-line word diffs on changed spans.
 */
export const DiffRowView: React.FC<DiffRowViewProps> = ({ row, numberWidth, gutter }) => {
  const colors = useColors();

  if (row.kind === 'gap') {
    return (
      <Box>
        {gutter ? <Box flexShrink={0}>{gutter}</Box> : null}
        <Box noSelect="from-left-edge" flexShrink={0}>
          <Text color={colors.diff.gutterFg}>{`${' '.repeat(numberWidth)}  ⋮`}</Text>
        </Box>
      </Box>
    );
  }

  const no = row.kind === 'remove' ? row.oldNo : row.newNo;
  const number = numberWidth ? `${no === undefined ? '' : String(no)}`.padStart(numberWidth) + ' ' : '';
  const sign = row.kind === 'add' ? '+' : row.kind === 'remove' ? '-' : ' ';
  const isAdd = row.kind === 'add';
  const isRemove = row.kind === 'remove';
  const rowBg = isAdd ? colors.diff.addedBg : isRemove ? colors.diff.removedBg : undefined;
  const rowFg = isAdd ? colors.diff.addedFg : isRemove ? colors.diff.removedFg : colors.muted;
  const wordBg = isAdd ? colors.diff.addedWordBg : isRemove ? colors.diff.removedWordBg : undefined;

  return (
    <Box>
      {gutter ? <Box flexShrink={0}>{gutter}</Box> : null}
      <Box backgroundColor={rowBg} flexGrow={1} flexShrink={1}>
        <Box noSelect="from-left-edge" flexShrink={0}>
          <Text color={colors.diff.gutterFg}>{number}</Text>
          <Text color={rowFg}>{`${sign} `}</Text>
        </Box>
        <Box flexShrink={1}>
          {row.kind !== 'context' && row.spans && row.spans.length > 0 ? (
            <Text color={rowFg} wrap="truncate-end">
              {row.spans.map((span, idx) => (
                <Text
                  key={idx}
                  color={rowFg}
                  backgroundColor={span.changed ? wordBg : rowBg}
                  bold={span.changed}
                >
                  {span.text}
                </Text>
              ))}
            </Text>
          ) : (
            <Text color={rowFg} wrap="truncate-end">{row.text || ' '}</Text>
          )}
        </Box>
      </Box>
    </Box>
  );
};
