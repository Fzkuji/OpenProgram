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
import { tr } from '../../../i18n.js';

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
  ? tr(`${one.name} is ready: ${one.url}  (/preview opens or stops it)`, `${one.name} 已就绪：${one.url}  （/preview 可打开或停止）`)
  : tr(`${one.name} ended (exit code ${one.exit_code ?? '?'}). ${plainText(one.last_line)}`, `${one.name} 已结束（退出码 ${one.exit_code ?? '?'}）。${plainText(one.last_line)}`));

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
        ? { label: tr(`Open ${one.name}`, `打开 ${one.name}`), description: one.url, value: { open: one }, section: tr('Running', '运行中'), mark: { glyph: '●', tone: 'success' } }
        : { label: one.name, description: `${tr('starting…', '正在启动…')} ${plainText(one.last_line, 100)}`, value: null, section: tr('Running', '运行中'), mark: { glyph: '○', tone: 'warning' } },
      { label: tr(`Stop ${one.name}`, `停止 ${one.name}`), value: { stop: one }, section: tr('Running', '运行中') },
    ]),
    ...found.filter((item) => !isGoing(item)).flatMap((item): PickerItem<Choice>[] => {
      const failed = previews.find((one) => one.status === 'failed' && one.name === item.name && one.folder === item.folder);
      const why = failed
        ? tr(`ended (exit code ${failed.exit_code ?? '?'}): ${plainText(failed.last_line, 100)}`, `已结束（退出码 ${failed.exit_code ?? '?'}）：${plainText(failed.last_line, 100)}`)
        : item.command;
      const section = tr('Commands of this project', '此项目的命令');
      return [...(item.install ? [{
        // Choosing this row is the answer to whether packages are downloaded.
        label: tr(`Install and start ${item.name}`, `安装并启动 ${item.name}`), description: plainText(tr(`${item.install} in ${item.folder}, then ${item.installed_command || item.command}`, `在 ${item.folder} 中运行 ${item.install}，然后运行 ${item.installed_command || item.command}`), 200),
        value: { start: item, install: true }, section,
      }] : []), {
        label: item.install ? tr(`Start ${item.name} without installing`, `不安装，直接启动 ${item.name}`) : tr(`Start ${item.name}`, `启动 ${item.name}`),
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
      ? <PanelNote title={tr("Web preview", '网页预览')} tone="error" lines={[tr(`Not read: ${error}`, `未能读取：${error}`)]} onClose={close} />
      : <PanelNote title={tr("Web preview", '网页预览')} lines={[tr('Looking for the commands that serve this project…', '正在查找启动此项目的命令…')]} onClose={close} />;
  }
  const items = previewItems(data);
  if (!items.length) {
    return <PanelNote title={tr("Web preview", '网页预览')} lines={[tr('No command that serves a web page was found in this project.', '此项目中没有找到提供网页的命令。')]} onClose={close} />;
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
        .then(() => say(tr(`${value.stop.name} stopped.`, `${value.stop.name} 已停止。`)));
    request.catch((failure) => say(`${'start' in value ? tr(`${value.start.name} did not start`, `${value.start.name} 未启动`) : tr(`${value.stop.name} was not stopped`, `${value.stop.name} 未停止`)}: ${errorText(failure)}`))
      .finally(() => { setBusy(false); reload(); });
  };
  return <Picker title={tr("Web preview", '网页预览')} items={items} labelShare={0.4} onSelect={({ value }) => choose(value)} onCancel={close} />;
}
