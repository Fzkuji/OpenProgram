import React, { useState } from 'react';
import { Box, Text, useInput } from '../runtime/index';
import { useColors } from '../theme/ThemeProvider.js';
import { tailCells } from '../theme/paint.js';
import { usePanelWidth, useTerminalHeight } from '../utils/useTerminalWidth.js';
import { tr } from '../i18n.js';

/** One resolved setting, matching `openprogram.state.settings.get_settings()`. */
export interface SettingRow {
  key: string;
  group: string;
  label: string;
  widget: 'number' | 'text' | 'toggle' | 'enum' | 'status';
  apply: 'live' | 'next_start';
  help?: string;
  /** The Worker's Chinese words for the row. */
  label_zh?: string;
  help_zh?: string;
  value?: unknown;
  choices?: string[];
  /** What a choice is called, where its value does not say it. */
  choice_labels?: Record<string, { en: string; zh: string }>;
  set?: boolean;
  /** For read-only `status` rows: the slash command to run on enter. */
  action?: string;
  minimum?: number | null;
  effective?: unknown;
  source?: string;
}

/** The names of the groups in Chinese. */
export const GROUPS_ZH: Record<string, string> = {
  Agent: 'Agent',
  'Agent resources': 'Agent 资源',
  Backup: '备份',
  'Computer use': '操作电脑',
  Documents: '文档',
  Editor: '编辑器',
  Execution: '执行',
  'Harness Models': 'Harness 模型',
  Harnesses: 'Harness',
  Hooks: 'Hook',
  Interface: '界面',
  Knowledge: '知识库',
  'MCP server': 'MCP 服务器',
  Memory: '记忆',
  Models: '模型',
  Ports: '端口',
  Projects: '项目',
  Providers: '服务商',
  Recordings: '录制',
  Research: '深度研究',
  Sandbox: '沙箱',
  Search: '搜索',
  Security: '安全',
  Sessions: '会话',
  Storage: '存储',
  Telemetry: '遥测',
  Updates: '更新',
  Voice: '语音',
};
const labelOf = (row: SettingRow) => tr(row.label, row.label_zh || row.label);
const choiceName = (row: SettingRow) => {
  const named = row.choice_labels?.[String(row.value)];
  return named ? tr(named.en, named.zh) : String(row.value);
};
const groupOf = (group: string) => tr(group, GROUPS_ZH[group] ?? group);

export const resourceSettingSuffix = (row: SettingRow): string =>
  row.group === 'Agent resources' && row.source
    ? tr(`effective ${String(row.effective ?? 'unlimited')} · ${row.source}`, `实际 ${String(row.effective ?? '不限')} · ${row.source}`)
    : '';

/** A row that, instead of editing a value, launches an existing flow
 * (a dedicated picker or a login flow) by running a slash command. */
export interface ActionRow {
  label: string;
  command: string; // e.g. "/model", "/theme", "/login"
  hint?: string;
}

export interface SettingsPanelProps {
  rows: SettingRow[];
  /** Rows that delegate to an existing picker/flow (model, theme, …). */
  actions?: ActionRow[];
  /** Persist one setting over the worker WS (action `set_setting`). */
  onSet: (key: string, value: unknown) => void;
  /** Run a slash command (for action rows). */
  onRun?: (command: string) => void;
  onClose: () => void;
}

/**
 * In-app settings hub for the TUI — the visual counterpart to the
 * `openprogram config` / `setup` CLI. Schema-driven config settings edit
 * inline (toggles flip, enums cycle with ←/→, numbers open a digit buffer
 * on enter); "action" rows delegate to the existing dedicated pickers /
 * flows by running their slash command. Type to filter (handy for the long
 * Tools list); the view scroll-windows so it never overflows the terminal.
 * Values are owned by the parent: the panel sends `onSet` and re-renders
 * `rows` from the server's `setting_result`.
 */
export const SettingsPanel: React.FC<SettingsPanelProps> = ({
  rows, actions = [], onSet, onRun, onClose,
}) => {
  const colors = useColors();
  const width = usePanelWidth();
  const height = useTerminalHeight();
  const [index, setIndex] = useState(0);
  const [editKey, setEditKey] = useState<string | null>(null);
  const [buffer, setBuffer] = useState('');
  const [filter, setFilter] = useState('');

  // Filter by label (and group). Settings + actions both filterable.
  const fl = filter.toLowerCase();
  const hit = (label: string, group?: string) =>
    !fl || label.toLowerCase().includes(fl) || (group ?? '').toLowerCase().includes(fl);
  // The English words find a row in either language.
  const vSettings = rows.filter((r) => hit(r.label, r.group) || hit(labelOf(r), groupOf(r.group)));
  const vActions = actions.filter((a) => hit(a.label));

  const total = vSettings.length + vActions.length;
  const at = total ? Math.min(index, total - 1) : 0;
  const curSetting = at < vSettings.length ? vSettings[at] : undefined;
  const curAction = at >= vSettings.length ? vActions[at - vSettings.length] : undefined;

  // Display lines: settings grouped, then a "More" actions section. Each
  // setting/action carries its nav index `i` (position in the filtered list).
  type Line =
    | { kind: 'spacer' }
    | { kind: 'header'; label: string }
    | { kind: 'setting'; row: SettingRow; i: number }
    | { kind: 'action'; row: ActionRow; i: number };
  const lines: Line[] = [];
  let last = '';
  vSettings.forEach((row, i) => {
    if (row.group !== last) {
      if (lines.length > 0) lines.push({ kind: 'spacer' });
      lines.push({ kind: 'header', label: groupOf(row.group) });
      last = row.group;
    }
    lines.push({ kind: 'setting', row, i });
  });
  if (vActions.length) {
    if (lines.length > 0) lines.push({ kind: 'spacer' });
    lines.push({ kind: 'header', label: tr('More', '更多') });
    vActions.forEach((row, j) => lines.push({ kind: 'action', row, i: vSettings.length + j }));
  }

  // Scroll window: keep the selected row visible without overflowing.
  const baseOverhead = 7 /* border(2)+hdr+rule+topGap+marginBottom+BottomBar */ + (curSetting?.help ? 3 : 0);
  const rawBudget = Math.max(3, (height || 24) - baseOverhead);
  const maxVisible = lines.length > rawBudget ? Math.max(2, rawBudget - 2) : rawBudget;
  const selLine = lines.findIndex((l) => (l.kind === 'setting' || l.kind === 'action') && l.i === at);
  let start = 0;
  if (lines.length > maxVisible) {
    start = Math.min(
      Math.max(0, selLine - Math.floor(maxVisible / 2)),
      lines.length - maxVisible,
    );
  }
  const windowed = lines.slice(start, start + maxVisible);
  const moreAbove = start;
  const moreBelow = lines.length - (start + maxVisible);

  const commitEdit = () => {
    if (editKey === null) return;
    const v = buffer.trim();
    // number: ignore an empty buffer (keep the old value). text: allow
    // empty so a field can be cleared (e.g. unpin the Meridian profile).
    const isNumber = curSetting?.widget === 'number';
    if (!v.length) onSet(editKey, null);
    else if (!isNumber || (new RegExp(`^[${(curSetting?.minimum ?? 0) === 0 ? '0-9' : '1-9'}][0-9]*$`).test(v)
      && Number(v) >= (curSetting?.minimum ?? 0))) onSet(editKey, v);
    setEditKey(null);
    setBuffer('');
  };

  useInput((input, key) => {
    if (editKey !== null) {
      if (key.return) return commitEdit();
      if (key.escape) { setEditKey(null); setBuffer(''); return; }
      if (key.backspace || key.delete) { setBuffer((b) => b.slice(0, -1)); return; }
      if (curSetting?.widget === 'number') {
        if (/^[0-9]$/.test(input)) setBuffer((b) => (b + input).slice(0, 5));
      } else if (input && !key.ctrl && !key.meta && !/[\u0000-\u001f\u007f]/.test(input)) {
        // text: accept printable characters, modest length cap. An input method enters several at once.
        setBuffer((b) => (b + input).slice(0, 120));
      }
      return;
    }

    if (key.escape) {
      if (filter) { setFilter(''); setIndex(0); return; }
      return onClose();
    }
    if (total) {
      if (key.upArrow) { setIndex((i) => (Math.min(i, total - 1) - 1 + total) % total); return; }
      if (key.downArrow) { setIndex((i) => (Math.min(i, total - 1) + 1) % total); return; }
    }

    if (curAction) {
      if (key.return) { onClose(); onRun?.(curAction.command); return; }
    } else if (curSetting) {
      if (curSetting.widget === 'status' && key.return) {
        onClose(); onRun?.(curSetting.action ?? '/login'); return;
      }
      if (curSetting.widget === 'toggle' && (key.return || input === ' ')) {
        onSet(curSetting.key, !curSetting.value); return;
      }
      if (curSetting.widget === 'enum' && (key.leftArrow || key.rightArrow)) {
        const opts = curSetting.choices ?? [];
        if (opts.length) {
          const c = Math.max(0, opts.indexOf(String(curSetting.value)));
          const n = key.rightArrow ? (c + 1) % opts.length : (c - 1 + opts.length) % opts.length;
          onSet(curSetting.key, opts[n]);
        }
        return;
      }
      if ((curSetting.widget === 'number' || curSetting.widget === 'text') && key.return) {
        setEditKey(curSetting.key); setBuffer(String(curSetting.value ?? '')); return;
      }
    }

    // Type-to-filter (space is reserved for toggling).
    if (key.backspace || key.delete) { setFilter((f) => f.slice(0, -1)); setIndex(0); return; }
    if (input && !key.ctrl && !key.meta && /^[\p{L}\p{N}_.\-]+$/u.test(input)) {
      setFilter((f) => f + input); setIndex(0);
    }
  });

  const innerW = Math.max(16, width - 4);
  const labelW = Math.min(Math.max(10, Math.floor(innerW * 0.44)), Math.max(10, innerW - 12));
  const valueW = Math.max(8, Math.min(20, Math.floor(innerW * 0.24)));

  const renderValue = (row: SettingRow, selected: boolean): React.ReactNode => {
    const rowBg = selected ? colors.surface.selectionBg : colors.surface.subtle;
    if (editKey === row.key) {
      const clipped = tailCells(buffer, Math.max(1, valueW - 1));
      const shown = `${clipped.prefix ? '…' : ''}${clipped.text}`;
      return <Text color={colors.primary} backgroundColor={rowBg} wrap="truncate-end">{shown}▌</Text>;
    }
    if (row.widget === 'status') {
      const ok = !!row.value;
      return <Text color={ok ? colors.success : colors.muted} backgroundColor={rowBg} wrap="truncate-end">{ok ? tr('✓ set', '✓ 已设置') : tr('○ not set', '○ 未设置')}</Text>;
    }
    if (row.widget === 'toggle') {
      const on = !!row.value;
      return <Text color={on ? colors.success : colors.muted} backgroundColor={rowBg} wrap="truncate-end">{on ? tr('● on', '● 开') : tr('○ off', '○ 关')}</Text>;
    }
    if (row.widget === 'enum') {
      return <Text color={selected ? colors.text : colors.muted} backgroundColor={rowBg} wrap="truncate-end">‹ {choiceName(row)} ›</Text>;
    }
    return <Text color={selected ? colors.text : colors.muted} backgroundColor={rowBg} wrap="truncate-end">{String(row.value ?? '')}</Text>;
  };

  const footer = editKey !== null
    ? (curSetting?.widget === 'number'
        ? tr('type digits · enter save · esc cancel', '输入数字 · enter 保存 · esc 取消')
        : tr('type · enter save · esc cancel', '输入 · enter 保存 · esc 取消'))
    : curAction ? tr('↑↓ · enter open · type filter · esc', '↑↓ · enter 打开 · 输入筛选 · esc')
    : curSetting?.widget === 'status' ? tr('↑↓ · enter configure · type filter · esc', '↑↓ · enter 配置 · 输入筛选 · esc')
    : curSetting?.widget === 'toggle' ? tr('↑↓ · space toggle · type filter · esc', '↑↓ · space 切换 · 输入筛选 · esc')
    : curSetting?.widget === 'enum' ? tr('↑↓ · ←→ change · type filter · esc', '↑↓ · ←→ 更改 · 输入筛选 · esc')
    : tr('↑↓ · enter edit · type filter · esc', '↑↓ · enter 编辑 · 输入筛选 · esc');

  return (
    <Box flexDirection="column" borderStyle="round" borderColor={colors.primary}
         backgroundColor={colors.surface.subtle} paddingX={1} marginBottom={1} width={width} flexShrink={0}>
      <Box justifyContent="space-between">
        <Box flexShrink={0}>
          <Text bold color={colors.primary}>
            {tr('Settings', '设置')}{filter ? <Text color={colors.text}> /{filter}</Text> : null}
          </Text>
        </Box>
        <Box flexShrink={1} marginLeft={1}>
          <Text color={colors.muted} wrap="truncate-end">{footer}</Text>
        </Box>
      </Box>
      <Text color={colors.markdown.hr}>{'─'.repeat(innerW)}</Text>

      <Box marginTop={1} flexDirection="column">
        {moreAbove > 0 ? <Text color={colors.muted}>  ↑ {moreAbove}{tr(' more', ' 项')}</Text> : null}
        {total === 0 ? <Text color={colors.muted}>{tr('  no settings match “', '  没有匹配的设置“')}{filter}”</Text> : null}
        {windowed.map((ln, li) => {
          if (ln.kind === 'spacer') {
            return li === 0 ? null : <Text key={`s-${li}`}> </Text>;
          }
          if (ln.kind === 'header') {
            return (
              <Box key={`h-${ln.label}-${li}`}>
                <Text bold color={colors.accent} wrap="truncate-end">{`── ${ln.label}`}</Text>
              </Box>
            );
          }
          const selected = ln.i === at;
          const rowBg = selected ? colors.surface.selectionBg : colors.surface.subtle;
          if (ln.kind === 'action') {
            return (
              <Box key={`a-${ln.row.command}`} backgroundColor={rowBg}>
                <Box flexShrink={0}>
                  <Text color={selected ? colors.primary : colors.border} backgroundColor={rowBg}>{selected ? '▌ ' : '  '}</Text>
                </Box>
                <Box width={labelW} flexShrink={0}>
                  <Text color={colors.text} backgroundColor={rowBg} bold={selected} wrap="truncate-end">
                    {ln.row.label}
                  </Text>
                </Box>
                <Box flexShrink={1}>
                  <Text color={selected ? colors.text : colors.muted} backgroundColor={rowBg} wrap="truncate-end">{ln.row.hint ?? ln.row.command} ›</Text>
                </Box>
              </Box>
            );
          }
          const next = ln.row.apply === 'next_start';
          const resourceSuffix = resourceSettingSuffix(ln.row);
          return (
            <Box key={ln.row.key} backgroundColor={rowBg}>
              <Box flexShrink={0}>
                <Text color={selected ? colors.primary : colors.border} backgroundColor={rowBg}>{selected ? '▌ ' : '  '}</Text>
              </Box>
              <Box width={labelW} flexShrink={0}>
                <Text color={colors.text} backgroundColor={rowBg} bold={selected} wrap="truncate-end">
                  {labelOf(ln.row)}
                </Text>
              </Box>
              <Box width={valueW} flexShrink={0}>
                {renderValue(ln.row, selected)}
              </Box>
              {next || resourceSuffix ? (
                <Box flexShrink={1}>
                  <Text color={colors.muted} backgroundColor={rowBg} wrap="truncate-end">
                    {next ? tr('· next start', '· 下次启动生效') : ''}
                    {next && resourceSuffix ? ' ' : ''}
                    {resourceSuffix ? `· ${resourceSuffix}` : ''}
                  </Text>
                </Box>
              ) : null}
            </Box>
          );
        })}
        {moreBelow > 0 ? <Text color={colors.muted}>  ↓ {moreBelow}{tr(' more', ' 项')}</Text> : null}
      </Box>

      {curSetting?.help ? (
        <Box marginTop={1} flexDirection="column">
          <Text color={colors.markdown.hr}>{'─'.repeat(innerW)}</Text>
          <Text color={colors.muted} wrap="truncate-end">{tr(curSetting.help, curSetting.help_zh || curSetting.help)}</Text>
        </Box>
      ) : null}
    </Box>
  );
};
