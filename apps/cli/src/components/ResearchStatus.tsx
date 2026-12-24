import React, { useEffect, useState } from 'react';
import { Box, Text } from '../runtime/index';
import type { BackendClient } from '../ws/client.js';
import { backendBase, backendFetch } from '../utils/backend.js';
import { usePanelWidth } from '../utils/useTerminalWidth.js';
import { useColors } from '../theme/ThemeProvider.js';
import { tr } from '../i18n.js';

/** What the Worker says about a research (`research/state.py` `summary`). */
export interface ResearchSnapshot {
  id: string;
  title: string;
  status: string;
  reason?: string;
  missing?: string;
  revision?: number;
  created_at?: number;
  plan?: { questions?: string[] } | null;
  limits?: { minutes?: number | null; cost_usd?: number | null; sources?: number | null };
  spent?: { seconds?: number; cost_usd?: number; cost_known?: boolean };
  active_since?: number | null;
  search_count?: number;
  source_count?: number;
  activity?: { kind?: string; text?: string } | null;
  deleted?: boolean;
}

const SHOWN_QUESTIONS = 8;
const TICK_MS = 10_000;
const WORKING = ['planning', 'researching', 'writing'];
const clean = (value: string) => value.replace(/\p{C}/gu, ' ').trim();

function snapshot(value: unknown): ResearchSnapshot | null | undefined {
  if (value === null) return null;
  const item = value as ResearchSnapshot | undefined;
  return item && typeof item === 'object' && typeof item.id === 'string' && typeof item.status === 'string' ? item : undefined;
}

/** The newer of two states: answers and frames can arrive out of order. A change (`changed`) of an earlier
 *  research, as when it is deleted on its page, leaves the present one. */
function newer(before: ResearchSnapshot | null, next: ResearchSnapshot | null, changed: boolean): ResearchSnapshot | null {
  if (next && before?.id === next.id && (before.revision ?? 0) > (next.revision ?? 0)) return before;
  if (changed && next && before && before.id !== next.id && (next.deleted || (before.created_at ?? 0) > (next.created_at ?? 0))) return before;
  return next?.deleted ? null : next;
}

interface View {
  sessionId?: string;
  research: ResearchSnapshot | null;
  /** The agent worked on it while this conversation was open here. */
  worked: boolean;
}

function useResearch(client: BackendClient, sessionId?: string): View {
  const [view, setView] = useState<View>({ sessionId, research: null, worked: false });
  useEffect(() => {
    let alive = true;
    setView({ sessionId, research: null, worked: false });
    if (!sessionId) return;
    const take = (next: ResearchSnapshot | null, changed = false) => {
      if (!alive) return;
      setView((now) => {
        const research = newer(now.research, next, changed);
        return { sessionId, research, worked: now.worked || (research !== null && WORKING.includes(research.status)) };
      });
    };
    const read = async () => {
      try {
        const url = `${backendBase()}/api/sessions/${encodeURIComponent(sessionId)}/research`;
        const reply = await backendFetch(url, { signal: AbortSignal.timeout(10000) });
        if (!reply.ok) return;
        const body = await reply.json() as { items?: unknown[] };
        const found = snapshot(body.items?.[0]);
        if (found) take(found);
      } catch {
        // The next frame brings its state.
      }
    };
    const off = client.on((frame) => {
      const data = ('data' in frame ? frame.data : null) as Record<string, unknown> | null;
      if (!data) return;
      const loaded = frame.type === 'session_loaded' && data.id === sessionId;
      const update = (frame.type as string) === 'research_update' && data.session_id === sessionId;
      if (!loaded && !update) return;
      const found = snapshot(data.research);
      if (found !== undefined) take(found, update);
    });
    const offState = client.onState((state) => { if (state === 'connected') void read(); });
    if (client.getState() === 'connected') void read();
    return () => { alive = false; off(); offState(); };
  }, [client, sessionId]);
  return view.sessionId === sessionId ? view : { sessionId, research: null, worked: false };
}

function stoppedText(reason: string): string {
  switch (reason) {
    case 'failed': return tr('stopped: the reply failed', '已停止：回复失败');
    case 'restart': return tr('stopped: OpenProgram ended meanwhile', '已停止：OpenProgram 中途退出');
    case 'limit': return tr('stopped at a limit', '达到上限，已停止');
    case 'no_plan': return tr('the agent asks', 'Agent 有问题');
    case 'no_report': return tr('stopped without a report', '已停止，没有报告');
    case 'not_started': return tr('not started', '未开始');
    default: return tr('stopped', '已停止');
  }
}

function stateText(research: ResearchSnapshot): string {
  switch (research.status) {
    case 'planning': return tr('planning', '正在制定计划');
    case 'planned': return tr('the plan waits for you', '计划等待你确认');
    case 'researching': return tr('searching and reading', '正在搜索和阅读');
    case 'writing': return tr('writing the report', '正在写报告');
    case 'done': return tr('report written', '报告已写好');
    default: return stoppedText(research.reason ?? '');
  }
}

const against = (value: string | number, limit: number | null | undefined) => (limit ? `${value}/${limit}` : String(value));

function progressText(research: ResearchSnapshot, now: number): string {
  const { limits = {}, spent = {} } = research;
  const running = research.active_since ? Math.max(0, now / 1000 - research.active_since) : 0;
  const minutes = against(Math.floor(((spent.seconds ?? 0) + running) / 60), limits.minutes);
  const searches = research.search_count ?? 0;
  const sources = against(research.source_count ?? 0, limits.sources);
  const cost = `${spent.cost_known === false ? '≥' : ''}$${(spent.cost_usd ?? 0).toFixed(2)}`;
  return [
    tr(`${searches} searches`, `${searches} 次搜索`),
    tr(`${sources} sources`, `来源 ${sources}`),
    tr(`${minutes} min`, `${minutes} 分钟`),
    against(cost, limits.cost_usd),
  ].join(' · ');
}

function nextCommands(status: string): string {
  switch (status) {
    case 'planned': return tr(
      '/research start · /research plan 1 <question> · /research plan add <question> · /research cancel',
      '/research start · /research plan 1 <问题> · /research plan add <问题> · /research cancel');
    case 'researching': return tr('Write the report now: /research finish', '现在写报告：/research finish');
    case 'stopped': return '/research continue · /research finish · /research cancel';
    case 'done': return tr(
      '/research report shows it · /research report FILE.docx saves it (.pdf, .md, .html)',
      '/research report 显示报告 · /research report FILE.docx 保存（.pdf、.md、.html）');
    default: return '';
  }
}

function missingText(research: ResearchSnapshot): string {
  if (!['planning', 'planned', 'researching'].includes(research.status)) return '';
  switch (research.missing) {
    case 'search': return tr('No web search: it works from addresses and files you name', '没有网页搜索：只能根据你给出的网址和文件研究');
    case 'read': return tr('No web fetch: only what the search cites counts as a source', '没有网页读取：只有搜索引用的内容算作来源');
    case 'both': return tr('Neither web search nor web fetch: switch web search on, or choose another Agent',
      '既没有网页搜索也没有网页读取：请打开网页搜索，或选择其他 Agent');
    default: return '';
  }
}

/** The research of the open conversation above the input box: the plan that waits, or what is searched and read. */
export function ResearchStatus({ client, sessionId }: { client: BackendClient; sessionId?: string }) {
  const { research, worked } = useResearch(client, sessionId);
  const colors = useColors();
  const width = usePanelWidth();
  const [now, setNow] = useState(() => Date.now());
  const running = !!research?.active_since;
  useEffect(() => {
    if (!running) return;
    setNow(Date.now());
    const timer = setInterval(() => setNow(Date.now()), TICK_MS);
    return () => clearInterval(timer);
  }, [running, research?.revision]);
  if (!research || research.status === 'cancelled' || (research.status === 'done' && !worked)) return null;

  const planned = research.status === 'planned';
  const questions = planned ? (research.plan?.questions ?? []).slice(0, SHOWN_QUESTIONS) : [];
  const left = planned ? (research.plan?.questions?.length ?? 0) - questions.length : 0;
  const doing = running && research.activity?.text ? clean(research.activity.text) : '';
  const activity = !doing ? '' : research.activity?.kind === 'search' ? tr(`Searching: ${doing}`, `搜索：${doing}`) : tr(`Reading ${doing}`, `阅读 ${doing}`);
  const missing = missingText(research);
  const commands = nextCommands(research.status);
  const progress = planned || research.status === 'planning' ? '' : progressText(research, now);
  const surface = colors.surface.subtle;

  return (
    <Box
      width={width}
      flexDirection="column"
      backgroundColor={surface}
      borderStyle="single"
      borderLeft
      borderTop={false}
      borderRight={false}
      borderBottom={false}
      borderLeftColor={research.status === 'stopped' ? colors.warning : colors.primary}
      paddingX={1}
      flexShrink={0}
    >
      <Text color={colors.muted} backgroundColor={surface} wrap="truncate-end">
        {[tr('Research', '研究'), stateText(research), progress].filter(Boolean).join(' · ')}
      </Text>
      <Text backgroundColor={surface} wrap="truncate-end">{clean(research.title)}</Text>
      {questions.map((question, index) => (
        <Text key={index} backgroundColor={surface} wrap="truncate-end">{`${index + 1}. ${clean(question)}`}</Text>
      ))}
      {left > 0 ? <Text color={colors.muted} backgroundColor={surface}>{tr(`and ${left} more: /research shows them`, `另有 ${left} 个：/research 可查看`)}</Text> : null}
      {activity ? <Text color={colors.muted} backgroundColor={surface} wrap="truncate-end">{activity}</Text> : null}
      {missing ? <Text color={colors.warning} backgroundColor={surface} wrap="truncate-end">{missing}</Text> : null}
      {commands ? <Text color={colors.muted} backgroundColor={surface} wrap="truncate-end">{commands}</Text> : null}
    </Box>
  );
}
