import React from 'react';
import { Box, Text } from '../../runtime/index';
import type { SlashCommand } from '../../commands/registry.js';
import { useColors } from '../../theme/ThemeProvider.js';
import { usePanelWidth } from '../../utils/useTerminalWidth.js';
import { tr } from '../../i18n.js';

export interface PromptInputHelpMenuProps {
  items: SlashCommand[];
  selectedIndex: number;
}

const MAX_VISIBLE = 8;

export const PromptInputHelpMenu: React.FC<PromptInputHelpMenuProps> = ({ items, selectedIndex }) => {
  const colors = useColors();
  const width = usePanelWidth();
  const innerW = Math.max(16, width - 4);
  const labelWidth = Math.min(20, Math.max(8, Math.floor(innerW * 0.30)));
  const descWidth = Math.max(4, innerW - 2 - labelWidth - 1);
  if (items.length === 0) {
    return (
      <Box
        borderStyle="round"
        borderColor={colors.border}
        backgroundColor={colors.surface.subtle}
        paddingX={1}
        width={width}
      >
        <Text color={colors.muted}>{tr('(no matching commands)', '（没有匹配的命令）')}</Text>
      </Box>
    );
  }

  // Window the visible items around selectedIndex so long lists scroll.
  const half = Math.floor(MAX_VISIBLE / 2);
  let start = Math.max(0, selectedIndex - half);
  const end = Math.min(items.length, start + MAX_VISIBLE);
  if (end - start < MAX_VISIBLE) start = Math.max(0, end - MAX_VISIBLE);
  const visible = items.slice(start, end);
  const arrows = [start > 0 ? '↑' : '', end < items.length ? '↓' : ''].filter(Boolean).join('');
  const countLabel = `${selectedIndex + 1}/${items.length}${arrows ? ` ${arrows}` : ''}`;
  const footer = width >= 70
    ? tr(`${countLabel} · ↑↓ choose · enter run · tab fill`, `${countLabel} · ↑↓ 选择 · enter 运行 · tab 补全`)
    : `${countLabel} · enter/tab`;

  return (
    <Box
      flexDirection="column"
      borderStyle="round"
      borderColor={colors.border}
      backgroundColor={colors.surface.subtle}
      paddingX={1}
      width={width}
    >
      {visible.map((c, i) => {
        const idx = start + i;
        const selected = idx === selectedIndex;
        const arrow = selected ? '▌' : ' ';
        const rowBg = selected ? colors.surface.selectionBg : colors.surface.subtle;
        return (
          <Box key={c.name} backgroundColor={rowBg}>
            <Box flexShrink={0}>
              <Text color={selected ? colors.primary : colors.border} backgroundColor={rowBg}>{arrow} </Text>
            </Box>
            <Box width={labelWidth} flexShrink={0}>
              <Text color={colors.text} backgroundColor={rowBg} bold={selected} wrap="truncate-end">
                /{c.name}
              </Text>
            </Box>
            <Box width={descWidth} flexShrink={1}>
              <Text color={selected ? colors.text : colors.muted} backgroundColor={rowBg} wrap="truncate-end">
                {c.description}
              </Text>
            </Box>
          </Box>
        );
      })}
      {items.length > MAX_VISIBLE ? (
        <Text color={colors.muted} wrap="truncate-end">{footer}</Text>
      ) : null}
    </Box>
  );
};
