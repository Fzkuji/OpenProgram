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
import { elapsedText, PanelNote, type PanelProps } from './panel.js';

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
        item.started_at ? elapsedText(item.started_at, work.now) : '',
        plainText(item.last_line, 120),
      ].filter(Boolean).join(' · '),
      value: item,
      mark: { glyph: '●', tone: 'success' as const },
      section: 'In the background',
    })),
    ...work.calls.map((call) => ({
      label: plainText(call.name, 60),
      description: [
        call.started_at ? elapsedText(call.started_at, work.now) : '',
        plainText(call.description, 120) || plainText(call.command, 120),
      ].filter(Boolean).join(' · '),
      value: null,
      mark: { glyph: '○', tone: 'muted' as const },
      section: 'Part of the running turn',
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
      ? <PanelNote title="Running" tone="error" lines={[`Not read: ${error}`]} onClose={close} />
      : <PanelNote title="Running" lines={['Loading…']} onClose={close} />;
  }
  if (chosen) {
    const path = `/api/process/${encodeURIComponent(chosen.id)}`;
    const query = `?session_id=${encodeURIComponent(sessionId)}`;
    const name = nameOf(chosen);
    const showOutput = () => {
      workerJson<{ output?: unknown }>(`${path}${query}`).then(({ output }) => {
        const lines = stripAnsi(typeof output === 'string' ? output : '').replace(/\r\n?/g, '\n').trimEnd().split('\n');
        const shown = lines.slice(-OUTPUT_LINES).join('\n');
        const left = lines.length > OUTPUT_LINES ? `… ${lines.length - OUTPUT_LINES} earlier lines\n` : '';
        say(shown.trim() ? `Output of ${name}:\n${left}${shown}` : `${name} has written nothing yet.`);
      }).catch((failure) => say(`Output not read: ${errorText(failure)}`));
    };
    const stop = () => {
      workerJson(`${path}/stop${query}`, { method: 'POST' })
        .then(() => { say(`Stopping ${name}.`); reload(); })
        .catch((failure) => say(`${name} was not stopped: ${errorText(failure)}`));
    };
    return (
      <Picker
        key={chosen.id}
        title={name}
        items={[
          { label: 'Show its output', description: `the last ${OUTPUT_LINES} lines`, value: 'output' },
          ...(chosen.can_stop ? [{ label: 'Stop it', value: 'stop' }] : []),
          { label: 'Back', value: 'back' },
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
    return <PanelNote title="Running" lines={['Nothing runs in the background of this conversation.', 'Sub-agents and other jobs: /jobs']} onClose={close} />;
  }
  return (
    <Picker
      key="list"
      title="Running · enter for output or stop"
      items={items}
      labelShare={0.5}
      onSelect={({ value }) => { if (value) setChosen(value); }}
      onCancel={close}
    />
  );
}
