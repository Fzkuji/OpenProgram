import React from 'react';
import { Box, Text } from '../runtime/index';
import { stringWidth } from '../runtime/ink/stringWidth.js';
import { useColors } from '../theme/ThemeProvider.js';
import { fitCells } from '../theme/paint.js';
import { useSimpleView } from '../utils/interfaceView.js';
import { usePanelWidth, useTerminalWidth } from '../utils/useTerminalWidth.js';
import { tr } from '../i18n.js';
import type { ThinkingEffort } from '../screens/repl/types.js';

export interface BottomBarProps {
  agent?: string;
  model?: string;
  conversationId?: string;
  /** Retained for callers that already track titles; BottomBar shows ids. */
  conversationTitle?: string;
  busy?: boolean;
  /** Last context stats (input/output tokens). */
  tokens?: { input?: number; output?: number };
  /** Permission tier for tool calls (the 5 modes, shift+tab cycles the
   *  safe four; /permissions reaches all five). */
  permissionMode?: 'ask' | 'acceptEdits' | 'plan' | 'auto' | 'bypass';
  /** Active thinking budget: off / minimal / low / medium / high / xhigh / max / ultra / persistent. */
  thinkingEffort?: ThinkingEffort;
  /** Fast mode (priority service tier) active on this session/model. */
  fastMode?: boolean;
  /** ws connection state. */
  connState?: 'connecting' | 'connected' | 'disconnected';
  /** Current session state for the right-side conversation indicator. */
  sessionStatus?: 'empty' | 'loaded' | 'active';
  /** Total context window in tokens (for the % indicator). */
  contextWindow?: number;
  /** Cache statistics from /api/sessions/{id}/tokens. cache_hit_rate is
   *  cache_read / (input + cache_read). cacheReadTotal is the running
   *  cache_read count across the branch. Both surface when the model
   *  is benefiting from prompt caching. */
  cacheHitRate?: number;
  cacheReadTotal?: number;
  /** Token measurement source mix from the server (provider_usage /
   *  tiktoken / heuristic). When mostly heuristic the bar prints a
   *  trailing '~' so the user knows the numbers are estimates. */
  tokenSourceMix?: Record<string, number>;
  /** True after the first Ctrl+C while the 800 ms double-press window
   *  is open. Replaces the regular hint with a confirm-to-exit prompt. */
  exitPending?: boolean;
  /** The chat is kept nowhere and deleted when it is left. */
  isPrivate?: boolean;
  /** Programs and MCP calls in the background of the conversation (/running). */
  runningCount?: number;
  /** Personal information is covered on the screen (/hide-personal). */
  hidesPersonal?: boolean;
}

const formatTokens = (n?: number): string | null => {
  if (typeof n !== 'number' || n <= 0) return null;
  if (n >= 10000) return `${(n / 1000).toFixed(1)}k`;
  return String(n);
};

const compact = (s: string | undefined, max: number): string | undefined => {
  if (!s) return s;
  return fitCells(s, max, false);
};

export const contextMeter = (ratio: number, cells = 6): string => {
  const clamped = Math.max(0, Math.min(1, ratio));
  const filled = Math.round(clamped * cells);
  return '▰'.repeat(filled) + '▱'.repeat(Math.max(0, cells - filled));
};

export const BottomBar: React.FC<BottomBarProps> = ({
  agent,
  model,
  conversationId,
  busy,
  tokens,
  permissionMode,
  thinkingEffort,
  fastMode = false,
  connState,
  sessionStatus = 'empty',
  contextWindow,
  cacheHitRate,
  cacheReadTotal,
  tokenSourceMix,
  exitPending,
  isPrivate,
  runningCount = 0,
  hidesPersonal = false,
}) => {
  const colors = useColors();
  // The simple view has the permission mode, the hint, the Agent and the model.
  const simple = useSimpleView();
  const cols = useTerminalWidth();

  // Bottom-bar left hint is context-only. Slash/file picker instructions
  // live beside those pickers, not in the persistent bottom bar.
  const hintLong = exitPending
    ? tr('press ctrl+c again to exit', '再按一次 ctrl+c 退出')
    : busy
    ? tr('esc to stop', 'esc 停止')
    : tr('ctrl+r search context', 'ctrl+r 搜索上下文');
  const hintShort = exitPending
    ? tr('ctrl+c again to exit', '再按 ctrl+c 退出')
    : busy
    ? tr('esc stop', 'esc 停止')
    : tr('ctrl+r search', 'ctrl+r 搜索');
  const showHint = Boolean(exitPending) || (cols >= 60 && hintLong.length > 0);
  const hint = cols >= 100 ? hintLong : hintShort;

  const inTokens = formatTokens(tokens?.input);
  const outTokens = formatTokens(tokens?.output);

  const showSession = !simple && cols >= 86;
  const showTokens = !simple && cols >= 96 && (inTokens || outTokens);
  const showContextPct = !simple && cols >= 112 && contextWindow && tokens?.input;
  const showBusyTag = cols >= 74;

  // Cap matches Welcome / PromptInput so the bar doesn't extend past
  // the input box edge on wide terminals.
  const width = usePanelWidth();
  const urgentExitOnly = Boolean(exitPending && cols < 64);

  const permLabel =
    permissionMode === 'bypass' ? (cols >= 64 ? tr('▸▸ bypass permissions', '▸▸ 跳过权限确认') : tr('▸▸ bypass', '▸▸ 跳过确认'))
    : permissionMode === 'auto' ? tr('▸▸ auto', '▸▸ 自动')
    : permissionMode === 'acceptEdits' ? (cols >= 64 ? tr('▸▸ accept edits', '▸▸ 接受编辑') : tr('▸▸ edits', '▸▸ 编辑'))
    : permissionMode === 'plan' ? tr('⏸ plan', '⏸ 计划')
    : tr('▸▸ manual', '▸▸ 手动');
  const permColor =
    permissionMode === 'auto' || permissionMode === 'acceptEdits' ? colors.warning
    : permissionMode === 'plan' ? colors.primary
    : colors.muted;
  const effortLabel = `✦${thinkingEffort ?? 'xhigh'}`;
  const leftFixedW = stringWidth(permLabel) + (simple ? 0 : 3 + stringWidth(effortLabel));
  const leftIdealW = urgentExitOnly
    ? stringWidth(`⚠ ${hint}`)
    : leftFixedW + (showHint ? 3 + stringWidth(hint) : 0);

  // Build prioritized right-side pills, preserving left-to-right display order.
  type RightItem = { key: string; priority: number; width: number; node: React.ReactNode };
  const candidates: RightItem[] = [];

  if (connState && connState !== 'connected') {
    const connText = connState === 'disconnected' ? tr('○ offline', '○ 离线') : tr('◌ connecting', '◌ 正在连接');
    candidates.push({
      key: 'conn',
      priority: 100,
      width: stringWidth(connText),
      node: (
        <Text color={connState === 'disconnected' ? colors.error : colors.warning}>
          {connText}
        </Text>
      ),
    });
  }

  if (isPrivate) {
    const text = tr('private', '私密');
    candidates.push({ key: 'private', priority: 95, width: stringWidth(text), node: <Text color={colors.primary}>{text}</Text> });
  }
  if (hidesPersonal) {
    const text = tr('personal info hidden', '个人信息已隐藏');
    candidates.push({ key: 'hidden', priority: 94, width: stringWidth(text), node: <Text color={colors.primary}>{text}</Text> });
  }
  if (!simple && fastMode) {
    const fastText = tr('⚡fast', '⚡高速');
    candidates.push({ key: 'fast', priority: 88, width: stringWidth(fastText), node: <Text color={colors.warning}>{fastText}</Text> });
  }
  if (runningCount > 0) {
    const runningText = tr(`${runningCount} running`, `${runningCount} 个运行中`);
    candidates.push({ key: 'running', priority: 80, width: stringWidth(runningText), node: <Text color={colors.success}>{runningText}</Text> });
  }

  const rawAgent = agent ?? '—';
  const agentText = compact(rawAgent, cols >= 120 ? 22 : cols >= 64 ? 16 : 12) ?? '—';
  candidates.push({
    key: 'agent',
    priority: 70,
    width: stringWidth(agentText),
    node: <>{agentText}</>,
  });

  if (cols >= 54) {
    const modelText = compact(model ?? '—', cols >= 120 ? 24 : 16) ?? '—';
    candidates.push({
      key: 'model',
      priority: 65,
      width: stringWidth(modelText),
      node: <>{modelText}</>,
    });
  }

  if (showSession) {
    const sessionLabel = compact(conversationId ?? tr('new chat', '新对话'), 18) ?? tr('new chat', '新对话');
    const dotColor = sessionStatus === 'active' ? colors.success : colors.muted;
    candidates.push({
      key: 'session',
      priority: 50,
      width: 2 + stringWidth(sessionLabel),
      node: (
        <>
          <Text color={dotColor}>{sessionStatus === 'active' ? '●' : '○'}</Text>
          <Text color={colors.muted}> {sessionLabel}</Text>
        </>
      ),
    });
  }

  if (showTokens) {
    const tokStr = [inTokens ? `↑${inTokens}` : '', outTokens ? `↓${outTokens}` : ''].filter(Boolean).join(' ');
    candidates.push({
      key: 'tokens',
      priority: 40,
      width: stringWidth(tokStr),
      node: (
        <>
          {inTokens ? <Text color={colors.muted}>↑{inTokens}</Text> : null}
          {inTokens && outTokens ? <Text color={colors.border}> </Text> : null}
          {outTokens ? <Text color={colors.muted}>↓{outTokens}</Text> : null}
        </>
      ),
    });
  }

  if (showContextPct) {
    const ratio = tokens.input! / contextWindow;
    let estimateHint = '';
    if (tokenSourceMix) {
      const total = Object.values(tokenSourceMix).reduce((a, b) => a + b, 0);
      const heur = tokenSourceMix['heuristic'] || 0;
      if (total > 0 && heur / total > 0.5) estimateHint = '~';
    }
    const meter = cols >= 120 ? `${contextMeter(ratio)} ` : '';
    const ctxText = `${meter}${formatTokens(tokens.input)}/${formatTokens(contextWindow)} (${Math.round(ratio * 100)}${estimateHint}%)`;
    candidates.push({
      key: 'context',
      priority: 75,
      width: stringWidth(ctxText),
      node: (
        <Text color={
          ratio > 0.85 ? colors.error
          : ratio > 0.65 ? colors.warning
          : colors.muted
        }>
          {ctxText}
        </Text>
      ),
    });
  }

  if (!simple && cols >= 100 && (cacheReadTotal && cacheReadTotal > 0)) {
    const cachePct = Math.round(((cacheHitRate ?? 0)) * 100);
    const cacheText = tr(`cache ${cachePct}%`, `缓存 ${cachePct}%`);
    candidates.push({
      key: 'cache',
      priority: 30,
      width: stringWidth(cacheText),
      node: <Text color={colors.success}>{cacheText}</Text>,
    });
  }

  if (busy && showBusyTag) {
    candidates.push({
      key: 'working',
      priority: 85,
      width: stringWidth(tr('working', '运行中')),
      node: <Text color={colors.warning}>{tr('working', '运行中')}</Text>,
    });
  }

  const innerW = Math.max(12, width - 2);
  const rightBudget = Math.max(8, innerW - (showHint ? leftIdealW : leftFixedW) - 2);
  const byPriority = [...candidates].sort((a, b) => b.priority - a.priority);
  const selectedKeys = new Set<string>();
  let usedW = 0;

  for (const item of byPriority) {
    const sep = selectedKeys.size > 0 ? 3 : 0;
    const rem = rightBudget - usedW - sep;
    if (selectedKeys.size === 0 || item.width <= rem) {
      selectedKeys.add(item.key);
      usedW += sep + item.width;
    } else if (item.key === 'agent' && rem >= 6) {
      const fitted = fitCells(rawAgent, rem, false);
      const fittedW = stringWidth(fitted);
      if (fittedW > 0 && fittedW <= rem) {
        item.node = <>{fitted}</>;
        item.width = fittedW;
        selectedKeys.add(item.key);
        usedW += sep + fittedW;
      }
    }
  }

  const rightParts: React.ReactNode[] = [];
  for (const item of candidates) {
    if (!selectedKeys.has(item.key)) continue;
    if (rightParts.length > 0) {
      rightParts.push(<Text key={`sep-${item.key}`} color={colors.border}> · </Text>);
    }
    rightParts.push(<React.Fragment key={`part-${item.key}`}>{item.node}</React.Fragment>);
  }

  return (
    <Box
      paddingX={1}
      justifyContent="space-between"
      width={width}
      height={1}
      overflow="hidden"
      flexShrink={0}
    >
      {urgentExitOnly ? (
        <Box flexShrink={1}>
          <Text color={colors.warning} wrap="truncate-end">{`⚠ ${hint}`}</Text>
        </Box>
      ) : (
        <Box flexShrink={showHint && !exitPending ? 1 : 0}>
          <Box flexShrink={0}>
            <Text wrap="truncate-end">
              <Text color={permColor}>{permLabel}</Text>
              {simple ? null : <Text color={colors.border}> · </Text>}
              {simple ? null : <Text color={colors.effort[thinkingEffort ?? 'xhigh'] ?? colors.effort.xhigh}>{effortLabel}</Text>}
            </Text>
          </Box>
          {showHint ? (
            <Box flexShrink={exitPending ? 0 : 1}>
              <Text wrap="truncate-end">
                <Text color={colors.border}> · </Text>
                <Text color={exitPending ? colors.warning : colors.muted}>{hint}</Text>
              </Text>
            </Box>
          ) : null}
        </Box>
      )}
      {!urgentExitOnly ? (
        <Box flexShrink={1} marginLeft={1}>
          <Text color={colors.muted} wrap="truncate-end">
            {rightParts}
          </Text>
        </Box>
      ) : null}
    </Box>
  );
};
