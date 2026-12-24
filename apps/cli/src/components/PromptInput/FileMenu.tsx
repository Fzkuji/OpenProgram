import React from 'react';
import { Box, Text } from '../../runtime/index';
import { FileMatch } from '../../utils/fileCompletions.js';
import { useColors } from '../../theme/ThemeProvider.js';
import { usePanelWidth } from '../../utils/useTerminalWidth.js';
import { tr } from '../../i18n.js';

export interface FileMenuProps {
  items: FileMatch[];
  selectedIndex: number;
  /** The answer to what is typed is not here yet. */
  searching?: boolean;
  /** Enter or Tab was pressed and waits for that answer. */
  waiting?: boolean;
  /** Why the files are not all of them, or why there are none. */
  problem?: string;
}

const MAX_VISIBLE = 8;

export const FileMenu: React.FC<FileMenuProps> = ({ items, selectedIndex, searching = false, waiting = false, problem }) => {
  const colors = useColors();
  const width = usePanelWidth();
  const innerW = Math.max(16, width - 4);
  const pathWidth = Math.max(4, innerW - 2);
  if (items.length === 0) {
    return (
      <Box
        borderStyle="round"
        borderColor={colors.border}
        backgroundColor={colors.surface.subtle}
        paddingX={1}
        width={width}
      >
        <Text color={colors.muted}>({searching ? `${tr('searching…', '正在搜索…')}${waiting ? tr(' · enter again sends the message as it is', ' · 再按 enter 按原样发送') : ''}` : problem ?? tr('no matching files', '没有匹配的文件')})</Text>
      </Box>
    );
  }

  const half = Math.floor(MAX_VISIBLE / 2);
  let start = Math.max(0, selectedIndex - half);
  const end = Math.min(items.length, start + MAX_VISIBLE);
  if (end - start < MAX_VISIBLE) start = Math.max(0, end - MAX_VISIBLE);
  const visible = items.slice(start, end);
  const arrows = [start > 0 ? '↑' : '', end < items.length ? '↓' : ''].filter(Boolean).join('');
  const countLabel = `${selectedIndex + 1}/${items.length}${arrows ? ` ${arrows}` : ''}`;
  const footer = width >= 70
    ? tr(`${countLabel} · ↑↓ choose · enter/tab insert · esc cancel`, `${countLabel} · ↑↓ 选择 · enter/tab 插入 · esc 取消`)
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
      {visible.map((m, i) => {
        const idx = start + i;
        const selected = idx === selectedIndex;
        const rowBg = selected ? colors.surface.selectionBg : colors.surface.subtle;
        return (
          <Box key={m.path} backgroundColor={rowBg}>
            <Box flexShrink={0}>
              <Text color={selected ? colors.primary : colors.border} backgroundColor={rowBg}>
                {selected ? '▌ ' : '  '}
              </Text>
            </Box>
            <Box width={pathWidth} flexShrink={1}>
              <Text
                color={colors.text}
                backgroundColor={rowBg}
                bold={selected}
                wrap="truncate-end"
              >
                {m.path}
                {m.isDir ? '/' : ''}
              </Text>
            </Box>
          </Box>
        );
      })}
      {items.length > MAX_VISIBLE ? (
        <Text color={colors.muted} wrap="truncate-end">{footer}</Text>
      ) : null}
      {searching && waiting ? <Text color={colors.muted} wrap="truncate-end">{tr('(searching… · enter again inserts the marked one)', '（正在搜索… · 再按 enter 插入标记的文件）')}</Text> : null}
      {problem ? <Text color={colors.muted} wrap="truncate-end">({problem})</Text> : null}
    </Box>
  );
};
