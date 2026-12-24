/**
 * /preview: the commands that serve the conversation's web project, and the
 * ones that run (openprogram/host/web_preview.py). A started one is a process
 * of the conversation, so /running lists it as well.
 */
import React, { useEffect, useState } from 'react';
import { Picker, type PickerItem } from '../../../components/Picker.js';
import { openInBrowser } from '../../../utils/backend.js';
import { errorText, onWorkerChange, plainText, useLoaded, workerJson } from '../../../utils/workerApi.js';
import { PanelNote, type PanelProps } from './panel.js';

interface Found { name: string; command: string; folder: string; install: string; installed_command?: string }
interface Preview {
  id: string; name: string; folder: string; url: string;
  status: 'starting' | 'ready' | 'failed' | 'stopped';
  exit_code: number | null; last_line: string;
}
interface Previews { previews: Preview[]; found?: Found[] }
type Choice = { open: Preview } | { stop: Preview } | { start: Found; install?: boolean } | null;

/** A server announces its address without a change of its record, so a starting one is read again. */
const LOOK_MS = 1000;

/** How long a server may take before nothing more is said about it; /preview goes on showing it. */
const READY_WAIT_MS = 180_000;

const endText = (one: Preview): string => (one.status === 'ready'
  ? `${one.name} is ready: ${one.url}  (/preview opens or stops it)`
  : `${one.name} ended (exit code ${one.exit_code ?? '?'}). ${plainText(one.last_line)}`);

/** Says when a server started here answers or has ended, also after the panel was closed. */
export async function tellWhenReady(
  base: string, started: Pick<Preview, 'id'>, say: (text: string) => void, lookMs = LOOK_MS,
): Promise<void> {
  const until = Date.now() + READY_WAIT_MS;
  while (Date.now() < until) {
    await new Promise((resolve) => setTimeout(resolve, lookMs));
    const read = await workerJson<Previews>(`${base}?find=false`).catch(() => null);
    if (!read) continue;
    const now = read.previews.find((one) => one.id === started.id);
    if (now?.status === 'starting') continue;
    // One that was stopped has left the list.
    if (now) say(endText(now));
    return;
  }
}

const pageOf = (url: string): string | null => {
  try {
    const { protocol, href } = new URL(url);
    return protocol === 'http:' || protocol === 'https:' ? href : null;
  } catch { return null; }
};

export function previewItems({ previews, found = [] }: Previews): PickerItem<Choice>[] {
  const goingOn = previews.filter((one) => one.status === 'starting' || one.status === 'ready');
  const isGoing = (item: Found) => goingOn.some((one) => one.name === item.name && one.folder === item.folder);
  return [
    ...goingOn.flatMap((one): PickerItem<Choice>[] => [
      one.status === 'ready'
        ? { label: `Open ${one.name}`, description: one.url, value: { open: one }, section: 'Running', mark: { glyph: '●', tone: 'success' } }
        : { label: one.name, description: `starting… ${plainText(one.last_line, 100)}`, value: null, section: 'Running', mark: { glyph: '○', tone: 'warning' } },
      { label: `Stop ${one.name}`, value: { stop: one }, section: 'Running' },
    ]),
    ...found.filter((item) => !isGoing(item)).flatMap((item): PickerItem<Choice>[] => {
      const failed = previews.find((one) => one.status === 'failed' && one.name === item.name && one.folder === item.folder);
      const why = failed
        ? `ended (exit code ${failed.exit_code ?? '?'}): ${plainText(failed.last_line, 100)}`
        : item.command;
      const section = 'Commands of this project';
      return [...(item.install ? [{
        // Choosing this row is the answer to whether packages are downloaded.
        label: `Install and start ${item.name}`, description: plainText(`${item.install} in ${item.folder}, then ${item.installed_command || item.command}`, 200),
        value: { start: item, install: true }, section,
      }] : []), {
        label: item.install ? `Start ${item.name} without installing` : `Start ${item.name}`,
        description: plainText(why, 200), value: { start: item }, section,
        ...(failed ? { mark: { glyph: '✗', tone: 'error' as const } } : {}),
      }];
    }),
  ];
}

export function PreviewPanel({ client, sessionId = '', say, close }: PanelProps) {
  const base = `/api/session/${encodeURIComponent(sessionId)}/web-preview`;
  const { data, error, loading, reload } = useLoaded((signal) => workerJson<Previews>(base, { signal }));
  const [busy, setBusy] = useState(false);
  const isStarting = !!data?.previews.some((one) => one.status === 'starting');
  useEffect(() => onWorkerChange(client, 'processes', reload), [client, reload]);
  useEffect(() => {
    if (!isStarting) return;
    const timer = setInterval(reload, LOOK_MS);
    return () => clearInterval(timer);
  }, [isStarting, reload]);

  if (!data) {
    return error && !loading
      ? <PanelNote title="Web preview" tone="error" lines={[`Not read: ${error}`]} onClose={close} />
      : <PanelNote title="Web preview" lines={['Looking for the commands that serve this project…']} onClose={close} />;
  }
  const items = previewItems(data);
  if (!items.length) {
    return <PanelNote title="Web preview" lines={['No command that serves a web page was found in this project.']} onClose={close} />;
  }
  const choose = (value: Choice) => {
    if (!value || busy) return;
    if ('open' in value) {
      const page = pageOf(value.open.url);
      if (page) openInBrowser(page);
      say(`${value.open.name}: ${value.open.url}`);
      close();
      return;
    }
    setBusy(true);
    const request = 'start' in value
      ? workerJson<{ preview: Preview }>(base, { method: 'POST', body: { name: value.start.name, ...(value.install ? { install: true } : {}) } })
        .then(({ preview }) => {
          if (preview.status === 'starting') void tellWhenReady(base, preview, say);
          else say(endText(preview));
        })
      : workerJson(`/api/process/${encodeURIComponent(value.stop.id)}/stop?session_id=${encodeURIComponent(sessionId)}`, { method: 'POST' })
        .then(() => say(`${value.stop.name} stopped.`));
    request.catch((failure) => say(`${'start' in value ? `${value.start.name} did not start` : `${value.stop.name} was not stopped`}: ${errorText(failure)}`))
      .finally(() => { setBusy(false); reload(); });
  };
  return <Picker title="Web preview" items={items} labelShare={0.4} onSelect={({ value }) => choose(value)} onCancel={close} />;
}
