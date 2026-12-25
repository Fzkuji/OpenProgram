import React, { useState } from 'react';
import { Box, Text, useDeclaredCursor, useInput } from '../runtime/index';
import { stringWidth } from '../runtime/ink/stringWidth.js';
import { useColors } from '../theme/ThemeProvider.js';
import { tailCells } from '../theme/paint.js';
import { usePanelWidth } from '../utils/useTerminalWidth.js';
import { tr } from '../i18n.js';

export interface LineInputProps {
  /** Label shown above the input box. */
  label: string;
  /** Optional helper line under the label. */
  hint?: string;
  /** When true, each typed char renders as `•`. For tokens / passwords. */
  mask?: boolean;
  /** Initial value. */
  initial?: string;
  /** Called on Enter with the final value. */
  onSubmit: (value: string) => void;
  /** Called on Esc. */
  onCancel: () => void;
}

const printableInput = (input: string): string =>
  input.replace(/[\u0000-\u001f\u007f]/g, '');

const dropLastCodePoint = (value: string): string =>
  Array.from(value).slice(0, -1).join('');

/**
 * Single-line text input. Used by the channel-account register flow
 * (`/channel` → register → account_id → token).
 */
export const LineInput: React.FC<LineInputProps> = ({
  label, hint, mask, initial, onSubmit, onCancel,
}) => {
  const colors = useColors();
  const width = usePanelWidth();
  const [value, setValue] = useState<string>(initial ?? '');

  useInput((input, key) => {
    if (key.escape) {
      onCancel();
      return;
    }
    if (key.return) {
      onSubmit(value);
      return;
    }
    if (key.backspace || key.delete) {
      setValue(dropLastCodePoint);
      return;
    }
    if (input && !key.ctrl && !key.meta) {
      const text = printableInput(input);
      if (text) setValue((v) => v + text);
    }
  });

  const display = mask ? '•'.repeat(Array.from(value).length) : value;
  const innerW = Math.max(8, width - 4);
  const clipped = tailCells(display, Math.max(4, innerW - 3));
  const cursorRef = useDeclaredCursor({
    line: 0,
    column: 2 + (clipped.prefix ? 1 : 0) + stringWidth(clipped.text),
    active: true,
  });

  return (
    <Box
      flexDirection="column"
      borderStyle="round"
      borderColor={colors.primary}
      backgroundColor={colors.surface.subtle}
      paddingX={1}
      marginBottom={1}
      width={width}
      flexShrink={0}
    >
      <Text bold color={colors.primary} backgroundColor={colors.surface.subtle} wrap="truncate-end">{label}</Text>
      {hint ? <Text color={colors.muted} backgroundColor={colors.surface.subtle} wrap="truncate-end">{hint}</Text> : null}
      <Box ref={cursorRef}>
        <Box flexShrink={0}>
          <Text color={colors.primary} backgroundColor={colors.surface.subtle}>{'> '}</Text>
        </Box>
        {clipped.prefix ? <Text color={colors.border} backgroundColor={colors.surface.subtle}>…</Text> : null}
        <Text color={colors.text} backgroundColor={colors.surface.subtle}>{clipped.text}</Text>
        <Box flexShrink={0}>
          <Text color={colors.primary} backgroundColor={colors.surface.subtle}>█</Text>
        </Box>
      </Box>
      <Text color={colors.muted} backgroundColor={colors.surface.subtle} wrap="truncate-end">{tr('enter submit · esc cancel', 'enter 提交 · esc 取消')}</Text>
    </Box>
  );
};
