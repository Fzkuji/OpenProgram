/**
 * /running: what goes on in the background of the conversation. Commands the
 * agent moved there and MCP tool calls that outlast their turn's wait are the
 * same records (openprogram/extensions/mcp/background.py), so both are listed
 * with their progress and can be stopped. The calls the turn itself waits for
 * stand below them; those end with the turn.
 */
import React, { useEffect, useState } from 'react';
import stripAnsi from 'strip-ansi';
import { Picker, type PickerItem } from '../../../components/Picker.js';
import { errorText, onWorkerChange, plainText, useLoaded, workerJson } from '../../../utils/workerApi.js';
import type { BackendClient } from '../../../ws/client.js';
import { PanelNote, type PanelProps } from './panel.js';
import { formatElapsed } from '../../../../../web/lib/format-utils/elapsed-text.ts';
import { tr } from '../../../i18n.js';

export interface BackgroundProcess {
  id: string;
  title?: string | null;
  display?: string;
  command?: string;
  status: string;
  started_at?: number;
  exit_code?: number | null;
  backend_id?: string;
  can_stop?: boolean;
  last_line?: string | null;
}
interface TurnCall { id: string; name: string; description?: string; command?: string; started_at?: number }
export interface RunningWork { items: BackgroundProcess[]; calls: TurnCall[]; now: number }

const OUTPUT_LINES = 40;

export const readRunning = (sessionId: string, signal?: AbortSignal) =>
  workerJson<RunningWork>(`/api/session/${encodeURIComponent(sessionId)}/processes`, { signal });

const nameOf = (item: BackgroundProcess): string =>
  plainText(item.title, 120) || plainText(item.display, 120) || plainText(item.command, 120) || item.id;

export function runningItems(work: RunningWork): PickerItem<BackgroundProcess | null>[] {
  return [
    ...work.items.map((item) => ({
      label: nameOf(item),
      description: [
        item.backend_id === 'mcp' ? 'MCP' : '',
        item.started_at ? formatElapsed(work.now - item.started_at, tr) : '',
        plainText(item.last_line, 120),
      ].filter(Boolean).join(' · '),
      value: item,
      mark: { glyph: '●', tone: 'success' as const },
      section: tr('In the background', '在后台'),
    })),
    ...work.calls.map((call) => ({
      label: plainText(call.name, 60),
      description: [
        call.started_at ? formatElapsed(work.now - call.started_at, tr) : '',
        plainText(call.description, 120) || plainText(call.command, 120),
      ].filter(Boolean).join(' · '),
      value: null,
      mark: { glyph: '○', tone: 'muted' as const },
      section: tr('Part of the running turn', '属于正在运行的任务'),
    })),
  ];
}

/** How many programs and calls run in the background of the conversation shown; 0 while that is not known. */
export function useRunningCount(client: BackendClient, sessionId: string | undefined, turnIsActive: boolean): number {
  const [found, setFound] = useState<{ sessionId?: string; count: number }>({ count: 0 });
  useEffect(() => {
    if (!sessionId) return;
    const controller = new AbortController();
    const read = () => {
      if (client.getState() !== 'connected') return;
      readRunning(sessionId, controller.signal).then(
        ({ items }) => { if (Array.isArray(items)) setFound({ sessionId, count: items.length }); },
        () => { /* the next change reads again */ },
      );
    };
    read();
    const off = onWorkerChange(client, 'processes', read);
    return () => { off(); controller.abort(); };
  }, [client, sessionId, turnIsActive]);
  return found.sessionId === sessionId ? found.count : 0;
}

export function RunningPanel({ client, sessionId = '', say, close }: PanelProps) {
  const { data, error, loading, reload } = useLoaded((signal) => readRunning(sessionId, signal));
  const [chosen, setChosen] = useState<BackgroundProcess | null>(null);
  useEffect(() => onWorkerChange(client, 'processes', reload), [client, reload]);

  if (!data) {
    return error && !loading
      ? <PanelNote title={tr("Running", '运行中')} tone="error" lines={[tr(`Not read: ${error}`, `未能读取：${error}`)]} onClose={close} />
      : <PanelNote title={tr("Running", '运行中')} lines={[tr('Loading…', '正在加载…')]} onClose={close} />;
  }
  if (chosen) {
    const path = `/api/process/${encodeURIComponent(chosen.id)}`;
    const query = `?session_id=${encodeURIComponent(sessionId)}`;
    const name = nameOf(chosen);
    const showOutput = () => {
      workerJson<{ output?: unknown }>(`${path}${query}`).then(({ output }) => {
        const lines = stripAnsi(typeof output === 'string' ? output : '').replace(/\r\n?/g, '\n').trimEnd().split('\n');
        const shown = lines.slice(-OUTPUT_LINES).join('\n');
        const left = lines.length > OUTPUT_LINES ? tr(`… ${lines.length - OUTPUT_LINES} earlier lines\n`, `… 前面还有 ${lines.length - OUTPUT_LINES} 行\n`) : '';
        say(shown.trim() ? tr(`Output of ${name}:\n${left}${shown}`, `${name} 的输出：\n${left}${shown}`) : tr(`${name} has written nothing yet.`, `${name} 还没有输出。`));
      }).catch((failure) => say(tr(`Output not read: ${errorText(failure)}`, `未能读取输出：${errorText(failure)}`)));
    };
    const stop = () => {
      workerJson(`${path}/stop${query}`, { method: 'POST' })
        .then(() => { say(tr(`Stopping ${name}.`, `正在停止 ${name}。`)); reload(); })
        .catch((failure) => say(tr(`${name} was not stopped: ${errorText(failure)}`, `${name} 未停止：${errorText(failure)}`)));
    };
    return (
      <Picker
        key={chosen.id}
        title={name}
        items={[
          { label: tr('Show its output', '显示输出'), description: tr(`the last ${OUTPUT_LINES} lines`, `最后 ${OUTPUT_LINES} 行`), value: 'output' },
          ...(chosen.can_stop ? [{ label: tr('Stop it', '停止它'), value: 'stop' }] : []),
          { label: tr('Back', '返回'), value: 'back' },
        ]}
        onSelect={({ value }) => {
          if (value === 'output') showOutput();
          else if (value === 'stop') stop();
          setChosen(null);
        }}
        onCancel={() => setChosen(null)}
      />
    );
  }
  const items = runningItems(data);
  if (!items.length) {
    return <PanelNote title={tr("Running", '运行中')} lines={[tr('Nothing runs in the background of this conversation.', '此对话没有后台内容在运行。'), tr('Sub-agents and other jobs: /jobs', '子 Agent 和其他任务：/jobs')]} onClose={close} />;
  }
  return (
    <Picker
      key="list"
      title={tr("Running · enter for output or stop", '运行中 · enter 查看输出或停止')}
      items={items}
      labelShare={0.5}
      onSelect={({ value }) => { if (value) setChosen(value); }}
      onCancel={close}
    />
  );
}
