import React, { useEffect, useState } from 'react';
import { Box, Text } from '../runtime/index';
import type { BackendClient, ConnectionState } from '../ws/client.js';
import { backendBase, backendFetch } from '../utils/backend.js';
import { usePanelWidth } from '../utils/useTerminalWidth.js';
import { useColors } from '../theme/ThemeProvider.js';
import { tr } from '../i18n.js';

interface GoalSnapshot {
  execution_id?: string;
  stop_requested?: boolean;
  version?: number;
  status: string;
  phase?: string;
  text?: string;
  checklist?: Array<{ done?: boolean }>;
  /** Where the Goal's latest task stands (`goal/chat.py` `progress`). */
  progress?: { step?: string | null; done?: number; total?: number } | null;
  questions?: Array<{ status?: string }>;
}
interface GoalView {
  sessionId?: string;
  goal?: GoalSnapshot | null;
  execution?: { execution_id?: string | null; status?: string; finished?: boolean | null };
  connection: ConnectionState;
  loading: boolean;
  failed: boolean;
}
const terminal = new Set(['achieved', 'impossible', 'cancelled', 'cleared']);
const clean = (value: string) => value.replace(/\p{C}/gu, ' ');

function snapshot(value: unknown): GoalSnapshot | null | undefined {
  if (value === null) return null;
  if (!value || typeof value !== 'object' || Array.isArray(value)) return undefined;
  const g = value as GoalSnapshot;
  if (typeof g.status !== 'string') return undefined;
  if (g.version !== undefined && (!Number.isSafeInteger(g.version) || g.version < 0)) return undefined;
  return g;
}

/** Read-only projection: the worker remains the sole owner of Goal state. */
function useGoalView(client: BackendClient, sessionId?: string): GoalView {
  const [view, setView] = useState<GoalView>({ sessionId, connection: client.getState(), loading: !!sessionId, failed: false });
  useEffect(() => {
    let alive = true;
    let request = 0;
    let events = 0;
    let controller: AbortController | undefined;
    setView({ sessionId, connection: client.getState(), loading: !!sessionId, failed: false });
    if (!sessionId) return;
    const apply = (goal: GoalSnapshot | null, execution?: GoalView['execution']) => setView((previous) => {
      if (!alive || previous.sessionId !== sessionId) return previous;
      if (goal && (previous.goal?.version ?? 0) > (goal.version ?? 0)) return previous;
      return { ...previous, goal, execution: execution?.execution_id === goal?.execution_id ? execution : undefined, loading: false, failed: false };
    });
    const refresh = async () => {
      const current = ++request;
      const atStart = events;
      controller?.abort();
      const own = controller = new AbortController();
      setView((v) => ({ ...v, loading: true, failed: false }));
      try {
        const response = await backendFetch(`${backendBase()}/api/sessions/${encodeURIComponent(sessionId)}/goal`, {
          signal: AbortSignal.any([own.signal, AbortSignal.timeout(10000)]),
        });
        if (!response.ok && response.status !== 404) throw new Error(tr('Goal read failed', '读取目标失败'));
        const body = response.status === 404 ? null : await response.json() as { goal?: unknown; execution?: GoalView['execution'] } | null;
        const value = response.status === 404 ? null : snapshot(body?.goal);
        if (value === undefined) throw new Error(tr('Invalid Goal snapshot', '目标快照无效'));
        if (!alive || current !== request || own.signal.aborted) return;
        // An unversioned absence cannot erase a live update received in flight.
        if (value !== null || events === atStart) apply(value, body?.execution);
        setView((v) => ({ ...v, loading: false }));
      } catch {
        if (alive && current === request && !own.signal.aborted) {
          setView((v) => ({ ...v, loading: false, failed: true }));
        }
      }
    };
    const off = client.on((frame) => {
      if (frame.type === 'execution.updated' && frame.execution.session_id === sessionId) {
        void refresh();
        return;
      }
      const data = ('data' in frame ? frame.data : null) as Record<string, unknown> | null;
      if (!data) return;
      const loaded = frame.type === 'session_loaded' && data.id === sessionId;
      const update = (frame.type as string) === 'goal_update'
        || (frame.type === 'chat_response' && data.type === 'goal_update');
      if (!loaded && !(update && data.session_id === sessionId)) return;
      const goal = snapshot(data.goal);
      if (goal === undefined) return;
      events++;
      // Legacy/no-Goal hydration has no version; never retract a live Goal.
      if (goal === null) setView((v) => v.goal ? v : { ...v, goal: null, loading: false });
      else apply(goal);
      if (goal?.execution_id) void refresh();
    });
    const offState = client.onState((connection) => {
      setView((v) => ({ ...v, connection }));
      if (connection === 'connected') void refresh();
      else { controller?.abort(); setView((v) => ({ ...v, loading: false })); }
    });
    if (client.getState() === 'connected') void refresh();
    return () => { alive = false; controller?.abort(); off(); offState(); };
  }, [client, sessionId]);
  return view.sessionId === sessionId ? view : {
    sessionId, connection: client.getState(), loading: !!sessionId, failed: false,
  };
}

export function GoalStatus({ client, sessionId }: { client: BackendClient; sessionId?: string }) {
  const view = useGoalView(client, sessionId);
  const colors = useColors();
  const width = usePanelWidth();
  const g = view.goal;
  const stopped = view.connection === 'connected' && !view.failed && !view.loading && view.execution?.finished === true;
  const stopPending = !!g?.stop_requested && !!g.execution_id && !stopped;
  if (!sessionId || (g && terminal.has(g.status) && !stopPending)) return null;
  if (!g && !view.failed && !view.loading && view.connection === 'connected') return null;
  const pending = Array.isArray(g?.questions) ? g.questions.filter((q) => q?.status === 'pending').length : 0;
  const checklist = Array.isArray(g?.checklist) ? g.checklist : [];
  const task = g?.progress && Number(g.progress.total) > 0 ? g.progress : null;
  // While the Goal works: the step in progress and its place. Otherwise the steps finished.
  const step = task && g?.status === 'active' && typeof task.step === 'string' ? clean(task.step).trim() : '';
  const finished = Number(task?.done) || 0;
  const progress = task ? (step ? `${step} ${Math.min(finished + 1, Number(task.total))}/${task.total}` : `${finished}/${task.total}`)
    : checklist.length ? `${checklist.filter((item) => item?.done).length}/${checklist.length}` : '';
  const saved = g ? tr('last confirmed', '上次确认') : tr('no snapshot', '没有快照');
  const freshness = view.connection !== 'connected' ? tr(`offline · ${saved}`, `离线 · ${saved}`)
    : view.failed ? tr(`refresh failed · ${saved}`, `刷新失败 · ${saved}`) : view.loading ? tr('refreshing', '正在刷新') : '';
  const doneCount = task ? finished : checklist.filter((item) => item?.done).length;
  const totalCount = task ? Number(task.total) : checklist.length;
  const barWidth = 6;
  const filledCells = totalCount > 0 ? Math.max(0, Math.min(barWidth, Math.round((doneCount / totalCount) * barWidth))) : 0;
  const warn = view.failed || view.connection !== 'connected';

  return (
    <Box
      width={width}
      flexDirection="column"
      backgroundColor={colors.surface.subtle}
      borderStyle="single"
      borderLeft
      borderTop={false}
      borderRight={false}
      borderBottom={false}
      borderLeftColor={warn ? colors.warning : colors.primary}
      paddingX={1}
      flexShrink={0}
    >
      <Box>
        <Text color={warn ? colors.warning : colors.muted} backgroundColor={colors.surface.subtle} wrap="truncate-end">
          {[tr('Goal', '目标'), g ? clean(g.status) : '', typeof g?.phase === 'string' ? clean(g.phase) : '', progress, pending ? tr(`${pending} pending`, `${pending} 个待处理`) : '', freshness].filter(Boolean).join(' · ')}
        </Text>
        {totalCount > 0 ? (
          <Box marginLeft={1} flexShrink={0}>
            {filledCells > 0 ? <Text color={colors.success} backgroundColor={colors.surface.subtle}>{'▓'.repeat(filledCells)}</Text> : null}
            {barWidth - filledCells > 0 ? <Text color={colors.border} backgroundColor={colors.surface.subtle}>{'░'.repeat(barWidth - filledCells)}</Text> : null}
          </Box>
        ) : null}
      </Box>
      <Text backgroundColor={colors.surface.subtle} wrap="truncate-end">{typeof g?.text === 'string' ? clean(g.text) : tr('Goal status unavailable', '目标状态不可用')}</Text>
      {g?.execution_id ? <Text color={colors.muted} backgroundColor={colors.surface.subtle} wrap="truncate-end">{
        view.connection !== 'connected' || view.failed || view.loading || !view.execution || view.execution.status === 'unavailable' ? tr('Execution status unknown', '执行状态未知')
          : stopped ? tr('Execution stopped', '执行已停止') : view.execution.status === 'cancelling' ? tr('Stopping', '正在停止')
          : stopPending ? tr('Stop not confirmed', '停止未得到确认') : tr(`Execution: ${clean(view.execution.status ?? 'unknown')}`, `执行：${clean(view.execution.status ?? 'unknown')}`)
      }</Text> : null}
      <Text color={colors.muted} backgroundColor={colors.surface.subtle}>{stopPending ? tr('Details: /goal · Retry stop: /goal stop', '详情：/goal · 重试停止：/goal stop') : tr('Details and controls: /goal', '详情和控制：/goal')}</Text>
    </Box>
  );
}
