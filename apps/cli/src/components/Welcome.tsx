import React from 'react';
import { Box, Text } from '../runtime/index';
import { useColors } from '../theme/ThemeProvider.js';
import { useTerminalWidth, usePanelWidth, useTerminalHeight } from '../utils/useTerminalWidth.js';
import { tr } from '../i18n.js';

export interface WelcomeStats {
  agent?: { id?: string; name?: string; model?: string } | null;
  // Total counts — server sends these so 0 is reachable. Welcome
  // falls back to top_*.length when an old server omits the count.
  agents_count?: number;
  programs_count?: number;
  skills_count?: number;
  conversations_count?: number;
  functions_count?: number;
  applications_count?: number;
  tools_count?: number;
  providers_count?: number;
  channels_count?: number;
  // Top-N preview lists.
  top_programs?: Array<{ name?: string; category?: string }>;
  top_functions?: Array<{ name?: string; category?: string }>;
  top_applications?: Array<{ name?: string; category?: string }>;
  top_skills?: Array<{ name?: string; slug?: string }>;
  top_agents?: Array<{ name?: string; id?: string }>;
  top_sessions?: Array<{ id?: string; title?: string }>;
  top_tools?: string[];
  top_providers?: string[];
  top_channels?: Array<{ channel?: string; id?: string }>;
}

export interface WelcomeProps {
  stats?: WelcomeStats;
  /** Expand the panel to consume the opening screen's available space. */
  fillAvailable?: boolean;
}

export type WelcomeMode =
  | 'inline'
  | 'summary'
  | 'one-row'
  | 'two-rows-compact'
  | 'two-rows-items';

export interface WelcomeLayout {
  mode: WelcomeMode;
  itemsPerTile: number;
}

export function getWelcomeLayout(
  layoutRows: number,
  fillAvailable: boolean,
): WelcomeLayout {
  const rows = Math.max(0, Math.floor(layoutRows));
  const itemsModeAt = fillAvailable ? 17 : 21;

  if (rows >= itemsModeAt) {
    return {
      mode: 'two-rows-items',
      itemsPerTile: fillAvailable
        ? Math.min(48, Math.max(0, Math.floor((rows - 11) / 2)))
        : Math.min(24, Math.max(0, Math.floor((rows - 19) / 2))),
    };
  }
  if (rows >= 11) return { mode: 'two-rows-compact', itemsPerTile: 0 };
  if (rows >= 8) return { mode: 'one-row', itemsPerTile: 0 };
  if (rows >= 5) return { mode: 'summary', itemsPerTile: 0 };
  return { mode: 'inline', itemsPerTile: 0 };
}

const fmt = (n?: number): string => (typeof n === 'number' ? String(n) : '—');

const pickCount = (
  explicit: number | undefined,
  listLen: number | undefined,
): number | undefined => {
  if (typeof explicit === 'number') return explicit;
  if (typeof listLen === 'number') return listLen;
  return undefined;
};

export function getColumnOverflow(
  totalCount: number | undefined,
  itemCount: number,
  renderedCount: number,
): number {
  const totalItems = Math.max(totalCount ?? itemCount, itemCount);
  return Math.max(0, totalItems - renderedCount);
}

interface ColumnSpec {
  count: string;
  totalCount?: number;
  label: string;
  items: string[];
}

const Column: React.FC<{
  spec: ColumnSpec;
  width: number;
  /** When true, items wrap into 2 sub-columns inside the column. */
  twoCols: boolean;
  /** Cap on number of item rows shown. */
  maxRows: number;
}> = ({ spec, width, twoCols, maxRows }) => {
  const colors = useColors();
  const innerWidth = Math.max(8, width - 2);
  const subWidth = twoCols ? Math.floor(innerWidth / 2) : innerWidth;
  const limitedItems = spec.items.slice(0, twoCols ? maxRows * 2 : maxRows);
  const overflow = getColumnOverflow(
    spec.totalCount,
    spec.items.length,
    limitedItems.length,
  );
  const rows: Array<[string, string | undefined]> = [];
  if (twoCols) {
    const half = Math.ceil(limitedItems.length / 2);
    for (let i = 0; i < half; i++) {
      rows.push([limitedItems[i] ?? '', limitedItems[i + half]]);
    }
  } else {
    for (const it of limitedItems) rows.push([it, undefined]);
  }
  return (
    <Box flexDirection="column" width={width} paddingX={1}>
      <Text wrap="truncate-end">
        <Text bold color={colors.welcome.sectionCount}>{spec.count}</Text>
        <Text bold color={colors.welcome.sectionTitle}>{` ${spec.label}`}</Text>
      </Text>
      {rows.map(([a, b], i) => (
        <Box key={i}>
          <Box width={subWidth}>
            <Text color={colors.muted} wrap="truncate-end">
              {a}
            </Text>
          </Box>
          {twoCols && b ? (
            <Box width={subWidth}>
              <Text color={colors.muted} wrap="truncate-end">
                {b}
              </Text>
            </Box>
          ) : null}
        </Box>
      ))}
      {overflow > 0 ? (
        <Text bold color={colors.welcome.sectionOverflow}>+{overflow}</Text>
      ) : null}
    </Box>
  );
};

export const Welcome: React.FC<WelcomeProps> = ({ stats, fillAvailable = false }) => {
  const colors = useColors();
  const cols = useTerminalWidth();
  const rows = useTerminalHeight();
  const width = usePanelWidth();
  const agentName = stats?.agent?.name ?? stats?.agent?.id ?? '—';
  const model = stats?.agent?.model ?? '—';

  const skillsCount = pickCount(stats?.skills_count, stats?.top_skills?.length);
  const skills: ColumnSpec = {
    count: fmt(skillsCount),
    totalCount: skillsCount,
    label: tr('skills', '技能'),
    items: (stats?.top_skills ?? [])
      .map((s) => s.name)
      .filter((s): s is string => !!s),
  };
  const agentsCount = pickCount(stats?.agents_count, stats?.top_agents?.length);
  const agentsCol: ColumnSpec = {
    count: fmt(agentsCount),
    totalCount: agentsCount,
    label: tr('agents', 'Agent'),
    items: (stats?.top_agents ?? [])
      .map((a) => a.name ?? a.id)
      .filter((s): s is string => !!s),
  };
  const sessionsCount = pickCount(
    stats?.conversations_count,
    stats?.top_sessions?.length,
  );
  const sessionsCol: ColumnSpec = {
    count: fmt(sessionsCount),
    totalCount: sessionsCount,
    label: tr('sessions', '对话'),
    items: (stats?.top_sessions ?? [])
      .map((s) => s.title ?? s.id)
      .filter((s): s is string => !!s),
  };
  const toolsCount = pickCount(stats?.tools_count, stats?.top_tools?.length);
  const tools: ColumnSpec = {
    count: fmt(toolsCount),
    totalCount: toolsCount,
    label: tr('tools', '工具'),
    items: stats?.top_tools ?? [],
  };
  const providersCount = pickCount(stats?.providers_count, stats?.top_providers?.length);
  const providers: ColumnSpec = {
    count: fmt(providersCount),
    totalCount: providersCount,
    label: tr('providers', '服务商'),
    items: stats?.top_providers ?? [],
  };
  const channelsCount = pickCount(stats?.channels_count, stats?.top_channels?.length);
  const channels: ColumnSpec = {
    count: fmt(channelsCount),
    totalCount: channelsCount,
    label: tr('channels', '渠道'),
    items: (stats?.top_channels ?? []).map((c) =>
      c.channel && c.id ? `${c.channel}:${c.id}` : c.channel ?? c.id ?? '',
    ),
  };
  // Programs split: "functions" = meta/builtin/external runtime helpers,
  // "applications" = the app/ subdir projects. When server doesn't
  // ship the split lists yet, derive them from top_programs by
  // category. Crucially, count and items now derive from the SAME
  // source — no more "1 functions" while listing 6 names.
  const fallbackPrograms = stats?.top_programs ?? [];
  const fnFromFallback = fallbackPrograms.filter(
    (p) => p.category && p.category !== 'app',
  );
  const appFromFallback = fallbackPrograms.filter((p) => p.category === 'app');
  const fnItems = stats?.top_functions ?? fnFromFallback;
  const appItems = stats?.top_applications ?? appFromFallback;
  const functionsCount = pickCount(stats?.functions_count, fnItems.length);
  const functions: ColumnSpec = {
    count: fmt(functionsCount),
    totalCount: functionsCount,
    label: tr('functions', '函数'),
    items: fnItems.map((p) => p.name).filter((s): s is string => !!s),
  };
  const applicationsCount = pickCount(stats?.applications_count, appItems.length);
  const applications: ColumnSpec = {
    count: fmt(applicationsCount),
    totalCount: applicationsCount,
    label: tr('applications', '应用'),
    items: appItems.map((p) => p.name).filter((s): s is string => !!s),
  };

  // Always 4×2 grid (8 tiles). Layout order:
  //   skills · agents · sessions · tools
  //   providers · channels · functions · applications
  const row1 = [skills, agentsCol, sessionsCol, tools];
  const row2 = [providers, channels, functions, applications];
  const rowAll = [...row1, ...row2];

  // Opening screen mode uses the vertical space that is otherwise empty
  // between Welcome and the bottom input. Once turns exist, Welcome goes
  // back to its natural compact height so the transcript gets the space.
  const targetPanelHeight = fillAvailable ? Math.max(0, rows - 5) : 0;
  const layoutRows = fillAvailable ? targetPanelHeight : rows;

  // Display modes by available height. In the opening screen,
  // layoutRows already excludes the fixed prompt/bottom bar area, so
  // the thresholds are based on panel rows, not terminal rows.
  const { mode, itemsPerTile } = getWelcomeLayout(layoutRows, fillAvailable);

  // Width per tile. Always 4 columns when cols >= 50; below that fall back
  // to a 2-col grid (4 rows of 2 tiles). Clamp to a minimum so a sudden
  // resize down to ~10 cols doesn't produce negative widths and crash Ink.
  const fourAcross = cols >= 50;
  const rawTileWidth = fourAcross
    ? Math.floor((width - 6) / 4)
    : Math.floor((width - 6) / 2);
  const tileWidth = Math.max(8, rawTileWidth);
  const twoSubCols = cols >= 130;
  // The 4 most useful tiles when only one row fits.
  const oneRowSubset = [skills, agentsCol, sessionsCol, tools];

  // Smallest fallback — no room for a panel. Still print one line so the
  // user knows what's going on.
  if (mode === 'inline') {
    return (
      <Box paddingX={1} marginBottom={0}>
        <Text color={colors.welcome.appTitle} bold>
          ◆ OpenProgram
        </Text>
        <Text color={colors.border}> · </Text>
        <Text color={colors.muted}>
          {agentName} · {model}
        </Text>
      </Box>
    );
  }

  const dividerWidth = Math.max(16, width - 6);

  return (
    <Box
      flexDirection="column"
      borderStyle="round"
      borderColor={colors.border}
      paddingX={2}
      paddingY={0}
      marginBottom={1}
      minHeight={fillAvailable ? targetPanelHeight : undefined}
      width={width}
    >
      {/* Title row — width={dividerWidth} matches the Welcome panel's
          inner width (border 2 + paddingX={2}*2 = 6). On normal widths
          "◆ OpenProgram" stays fixed while agent · model truncates
          cleanly if narrow. */}
      <Box justifyContent="space-between" width={dividerWidth}>
        <Box flexShrink={dividerWidth >= 36 ? 0 : 1}>
          <Text bold color={colors.welcome.appTitle} wrap="truncate-end">
            ◆ OpenProgram
          </Text>
        </Box>
        <Box flexShrink={1} marginLeft={1}>
          <Text color={colors.muted} wrap="truncate-end">
            {agentName} <Text color={colors.border}>·</Text> {model}
          </Text>
        </Box>
      </Box>
      {mode !== 'summary' ? (
        <Text color={colors.markdown.hr}>{'─'.repeat(dividerWidth)}</Text>
      ) : null}

      {/* Tile layout — mode switches based on terminal height. */}
      {mode === 'summary' ? null : mode === 'two-rows-items' && fourAcross ? (
        <>
          <Box marginTop={1}>
            {row1.map((c) => (
              <Column
                key={c.label}
                spec={c}
                width={tileWidth}
                twoCols={twoSubCols}
                maxRows={itemsPerTile}
              />
            ))}
          </Box>
          <Box marginTop={1}>
            {row2.map((c) => (
              <Column
                key={c.label}
                spec={c}
                width={tileWidth}
                twoCols={twoSubCols}
                maxRows={itemsPerTile}
              />
            ))}
          </Box>
        </>
      ) : mode === 'two-rows-compact' && fourAcross ? (
        <>
          <Box marginTop={1}>
            {row1.map((c) => (
              <Column
                key={c.label}
                spec={c}
                width={tileWidth}
                twoCols={false}
                maxRows={0}
              />
            ))}
          </Box>
          <Box marginTop={1}>
            {row2.map((c) => (
              <Column
                key={c.label}
                spec={c}
                width={tileWidth}
                twoCols={false}
                maxRows={0}
              />
            ))}
          </Box>
        </>
      ) : mode === 'one-row' && fourAcross ? (
        <Box marginTop={1}>
          {oneRowSubset.map((c) => (
            <Column
              key={c.label}
              spec={c}
              width={tileWidth}
              twoCols={false}
              maxRows={0}
            />
          ))}
        </Box>
      ) : (
        // Narrow (<50 cols) fallback: 2-across grid, drop items if tight.
        <Box flexDirection="column" marginTop={1}>
          {Array.from({ length: Math.ceil(rowAll.length / 2) }).map((_, r) => (
            <Box key={r}>
              {rowAll.slice(r * 2, r * 2 + 2).map((c) => (
                <Column
                  key={c.label}
                  spec={c}
                  width={tileWidth}
                  twoCols={false}
                  maxRows={mode === 'two-rows-items' ? Math.max(0, itemsPerTile - 1) : 0}
                />
              ))}
            </Box>
          ))}
        </Box>
      )}

      {mode === 'two-rows-items' ? (
        <Box marginTop={1}>
          <Text color={colors.markdown.hr}>{'─'.repeat(dividerWidth)}</Text>
        </Box>
      ) : null}
      <Box marginTop={mode === 'two-rows-items' ? 0 : 1}>
        <Text color={colors.muted}>
          {tr('Type a message and press ', '输入消息并按 ')}<Text color={colors.primary}>enter</Text>{tr(', or type', '，或输入')}{' '}
          <Text color={colors.primary}>/</Text>{tr(' to browse commands.', ' 浏览命令。')}
        </Text>
      </Box>
    </Box>
  );
};
