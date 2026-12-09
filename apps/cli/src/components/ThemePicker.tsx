import React, { useEffect, useRef, useState } from 'react';
import { Box, Text, useInput, useStdin } from '../runtime/index';
import { wrapAnsi } from '../runtime/ink/wrapAnsi.js';
import { useColors, usePreviewTheme, useThemeSetting, useTheme } from '../theme/ThemeProvider.js';
import { THEME_SETTINGS, THEME_LABELS, ThemeSetting } from '../theme/themes.js';
import { usePanelWidth, useTerminalHeight } from '../utils/useTerminalWidth.js';
import { setCachedSystemTheme, getSystemThemeName } from '../theme/systemTheme.js';
import { detectAutoTheme } from '../theme/autoTheme.js';

export interface ThemePickerProps {
  /** Called after the user confirms a choice (preview already saved). */
  onDone: (setting: ThemeSetting) => void;
  /** Called when the user cancels (preview already reverted). */
  onCancel: () => void;
}

/**
 * Live-preview theme selector. Arrow keys repaint the entire UI in the
 * highlighted theme; enter saves; esc reverts to the previously saved one.
 *
 * Modeled after Claude Code's ThemePicker — the value of "preview while
 * highlighting" is that the user can compare palettes against their actual
 * chat content (the messages still rendered behind the picker) instead of
 * guessing from a label.
 */
export const ThemePicker: React.FC<ThemePickerProps> = ({ onDone, onCancel }) => {
  const colors = useColors();
  const savedSetting = useThemeSetting();
  const { currentTheme } = useTheme();
  const { setPreviewTheme, savePreview, cancelPreview } = usePreviewTheme();
  const { querier } = useStdin();
  const width = usePanelWidth();
  const rows = useTerminalHeight();

  // Start the cursor on the saved setting so the user sees what's active.
  const initial = Math.max(0, THEME_SETTINGS.indexOf(savedSetting));
  const [index, setIndex] = useState(initial);
  const [resolvedAuto, setResolvedAuto] = useState<string>(getSystemThemeName());
  const settledRef = useRef(false);

  // Re-query auto-theme detection every time the picker opens. Runtime
  // refresh is owned by ThemeProvider; the picker also updates its local
  // "now" label so the user can see what auto currently resolves to.
  useEffect(() => {
    let cancelled = false;
    detectAutoTheme(querier).then((bg) => {
      if (cancelled || !bg) return;
      setCachedSystemTheme(bg);
      setResolvedAuto(bg);
    }).catch(() => {});
    return () => { cancelled = true; };
  }, [querier]);

  // Push the highlighted setting as a preview so the surrounding UI repaints.
  useEffect(() => {
    const setting = THEME_SETTINGS[index];
    if (setting) setPreviewTheme(setting);
  }, [index, setPreviewTheme]);

  // Revert preview on unexpected unmount (e.g. Esc via another handler or process exit mid-pick).
  useEffect(() => {
    return () => {
      if (!settledRef.current) cancelPreview();
    };
  }, [cancelPreview]);

  useInput((_input, key) => {
    if (key.escape) {
      settledRef.current = true;
      cancelPreview();
      onCancel();
      return;
    }
    if (key.return) {
      settledRef.current = true;
      const setting = THEME_SETTINGS[index];
      savePreview();
      if (setting) onDone(setting);
      return;
    }
    if (key.upArrow) {
      setIndex((i) => (i - 1 + THEME_SETTINGS.length) % THEME_SETTINGS.length);
      return;
    }
    if (key.downArrow) {
      setIndex((i) => (i + 1) % THEME_SETTINGS.length);
      return;
    }
  });

  const innerW = Math.max(16, width - 4);
  const headerHint = width >= 66
    ? 'arrow keys live-preview · enter save · esc revert'
    : '↑↓ preview · enter · esc';
  const descText =
    'The text below repaints in the highlighted theme — pick the one that reads cleanest against your terminal background.';
  const footerText = `Saved → ${savedSetting}  ·  rendering as ${currentTheme}`;
  const descLines = wrapAnsi(descText, innerW, { hard: true, trim: false }).split('\n').length;
  const footerLines = wrapAnsi(footerText, innerW, { hard: true, trim: false }).split('\n').length;
  const baseHeight =
    2 /* border */ + 1 /* header */ + 1 /* rule */ + 1 /* gap */ + descLines
    + 1 /* gap */ + THEME_SETTINGS.length + 1 /* gap */ + footerLines
    + 1 /* marginBottom */ + 1 /* BottomBar */;
  const showSwatch = baseHeight + 7 <= rows;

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
      <Box justifyContent="space-between">
        <Box flexShrink={0}>
          <Text bold color={colors.primary}>Theme</Text>
        </Box>
        <Box flexShrink={1} marginLeft={1}>
          <Text color={colors.muted} wrap="truncate-end">{headerHint}</Text>
        </Box>
      </Box>
      <Text color={colors.markdown.hr}>{'─'.repeat(innerW)}</Text>
      <Box marginTop={1} flexDirection="column">
        <Text color={colors.muted}>{descText}</Text>
      </Box>
      <Box marginTop={1} flexDirection="column">
        {THEME_SETTINGS.map((setting, i) => {
          const selected = i === index;
          const isSaved = setting === savedSetting;
          const rowBg = selected ? colors.surface.selectionBg : colors.surface.subtle;
          // For 'auto' show what it currently resolves to so the user can
          // tell whether OSC 11 actually came back from their terminal.
          const suffix = setting === 'auto'
            ? `  · now: ${resolvedAuto}`
            : isSaved ? '  · saved' : '';
          return (
            <Box key={setting} backgroundColor={rowBg}>
              <Box flexShrink={0}>
                <Text color={selected ? colors.primary : colors.border} backgroundColor={rowBg}>
                  {selected ? '▌ ' : '  '}
                </Text>
              </Box>
              <Box width={Math.max(10, Math.floor(width / 4))} flexShrink={0}>
                <Text color={selected ? colors.text : colors.text} backgroundColor={rowBg} bold={selected}>
                  {setting}
                </Text>
              </Box>
              <Box flexShrink={1}>
                <Text color={selected ? colors.text : colors.muted} backgroundColor={rowBg} wrap="truncate-end">
                  {THEME_LABELS[setting]}
                  {suffix}
                </Text>
              </Box>
            </Box>
          );
        })}
      </Box>
      {showSwatch ? (
        <Box
          marginTop={1}
          flexDirection="column"
          borderStyle="round"
          borderColor={colors.border}
          paddingX={1}
        >
          <Box
            backgroundColor={colors.user.bg}
            borderStyle="single"
            borderLeft
            borderTop={false}
            borderRight={false}
            borderBottom={false}
            borderLeftColor={colors.user.glyph}
            paddingX={1}
          >
            <Box flexShrink={0}>
              <Text backgroundColor={colors.user.bg} color={colors.user.glyph} bold>{'> '}</Text>
            </Box>
            <Box flexShrink={1}>
              <Text backgroundColor={colors.user.bg} color={colors.user.fg} wrap="truncate-end">refactor parser</Text>
            </Box>
          </Box>
          <Box paddingX={1}>
            <Text wrap="truncate-end">
              <Text color={colors.assistant.glyph}>● </Text>
              <Text>Updated </Text>
              <Text color={colors.markdown.inlineCodeFg} backgroundColor={colors.markdown.inlineCodeBg}>parse.ts</Text>
              <Text> — </Text>
              <Text bold>3 tests pass</Text>
            </Text>
          </Box>
          <Box backgroundColor={colors.diff.removedBg} paddingX={1}>
            <Text backgroundColor={colors.diff.removedBg} wrap="truncate-end">
              <Text color={colors.diff.gutterFg} backgroundColor={colors.diff.removedBg}>  12 </Text>
              <Text color={colors.diff.removedFg} backgroundColor={colors.diff.removedBg}>- const x = </Text>
              <Text color={colors.diff.removedFg} backgroundColor={colors.diff.removedWordBg} bold>1</Text>
            </Text>
          </Box>
          <Box backgroundColor={colors.diff.addedBg} paddingX={1}>
            <Text backgroundColor={colors.diff.addedBg} wrap="truncate-end">
              <Text color={colors.diff.gutterFg} backgroundColor={colors.diff.addedBg}>  12 </Text>
              <Text color={colors.diff.addedFg} backgroundColor={colors.diff.addedBg}>+ const x = </Text>
              <Text color={colors.diff.addedFg} backgroundColor={colors.diff.addedWordBg} bold>2</Text>
            </Text>
          </Box>
        </Box>
      ) : null}
      <Box marginTop={1}>
        <Text color={colors.muted}>
          Saved → <Text color={colors.text}>{savedSetting}</Text>
          <Text color={colors.border}>  ·  </Text>
          rendering as <Text color={colors.text}>{currentTheme}</Text>
        </Text>
      </Box>
    </Box>
  );
};
