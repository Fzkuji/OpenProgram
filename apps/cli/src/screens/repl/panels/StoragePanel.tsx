/**
 * /storage: what uses the disk by kind, clearing what may go, and the
 * conversations by size (openprogram/interfaces/server/routes/settings/storage.py).
 * The first look and one a day later measure by themselves; the panel says how
 * far that is and can end it.
 */
import React, { useEffect, useRef, useState } from 'react';
import { Picker, type PickerItem } from '../../../components/Picker.js';
import { Confirm } from '../../../ui/Confirm.js';
import { errorText, plainText, useLoaded, workerJson } from '../../../utils/workerApi.js';
import { sizeText } from './BackupPanel.js';
import { PanelNote, type PanelProps } from './panel.js';
import { RecordingsList, type SendsRecording } from './RecordingsList.js';
import { diskLine, type Disk } from '../useLowDisk.js';
import { agoText, countText } from '../../../../../web/lib/i18n/format.ts';
import { tr } from '../../../i18n.js';

interface Category {
  id: string; label: string; label_zh: string; about: string; about_zh: string; loses: string; loses_zh: string; page: string; bytes: number; clearable: number;
}
interface Storage {
  directory: string; disk: Disk | null; measured_at: number | null; old: boolean; total: number; categories: Category[];
  conversations: number; unreadable: number; running: { bytes?: number; files?: number } | null; failed: { code: string; message: string } | null; clearing: string | null;
}
interface Conversation { id: string; title: string; bytes: number; archived: boolean }
interface Conversations { rows: Conversation[]; next: number | null; total: number }
type Choice = 'measure' | 'cancel' | 'conversations' | 'recordings' | Category;

const LONG_MS = 20 * 60_000;
const FOLLOW_MS = 1000;
const LISTED = 50;

export function measuringText({ bytes = 0, files = 0 }: { bytes?: number; files?: number }): string {
  return files ? tr(`Measuring: ${countText(tr, files)} files, ${sizeText(bytes)}`, `正在统计：${countText(tr, files)} 个文件，${sizeText(bytes)}`) : tr('Measuring…', '正在统计…');
}

export function clearedText(label: string, { freed, left }: { freed: number; left: number }): string {
  return tr(
    `${label}: freed ${sizeText(freed)}.${left ? ` ${left} ${left === 1 ? 'part is' : 'parts are'} in use and stayed.` : ''}`,
    `${label}：已释放 ${sizeText(freed)}。${left ? `有 ${left} 项正在使用，未清除。` : ''}`,
  );
}

/** Why there are no new sizes. The Worker's own sentences are English. */
export function failureText({ code, message }: { code: string; message: string }): string {
  if (code === 'interrupted') return tr('Not measured: OpenProgram stopped before that was finished.', '未能统计：OpenProgram 在统计完成之前停止了。');
  if (code === 'crashed') return tr('Not measured: the process that measures ended early. The log says more.', '未能统计：统计进程提前结束，详情见日志。');
  return tr(`Not measured: ${plainText(message)}`, `未能统计：${plainText(message)}`);
}

const labelOf = (one: Category) => tr(one.label, one.label_zh);
const aboutOf = (one: Category) => tr(one.about, one.about_zh);

function ConversationsBySize({ say, close, back }: Pick<PanelProps, 'say' | 'close'> & { back: () => void }) {
  const { data, error, loading, reload } = useLoaded((signal) => workerJson<Conversations>(`/api/storage/conversations?limit=${LISTED}`, { signal }));
  const [chosen, setChosen] = useState<Conversation | null>(null);
  const [deleting, setDeleting] = useState(false);
  if (!data) {
    return error && !loading
      ? <PanelNote title={tr("Conversations by size", '按大小排列的会话')} tone="error" lines={[tr(`Not read: ${error}`, `未能读取：${error}`)]} onClose={back} onRetry={reload} />
      : <PanelNote title={tr("Conversations by size", '按大小排列的会话')} lines={[tr('Loading…', '正在加载…')]} onClose={back} />;
  }
  if (!data.rows.length) return <PanelNote title={tr("Conversations by size", '按大小排列的会话')} lines={[tr('There are no conversations.', '没有会话。')]} onClose={back} />;
  const nameOf = (one: Conversation) => plainText(one.title, 80) || tr('Untitled', '无标题');
  if (chosen && deleting) {
    return (
      <Confirm
        title={tr(`Delete "${nameOf(chosen)}" with its messages and files (${sizeText(chosen.bytes)})? What runs in it is stopped. It cannot be brought back.`, `删除“${nameOf(chosen)}”及其消息和文件（${sizeText(chosen.bytes)}）？其中正在运行的内容会停止。删除后无法恢复。`)}
        yesLabel={tr("Delete", '删除')} noLabel={tr("Cancel", '取消')} defaultYes={false}
        onCancel={() => setDeleting(false)}
        onConfirm={() => {
          setDeleting(false);
          setChosen(null);
          workerJson('/api/sessions/delete', { method: 'POST', body: { session_id: chosen.id }, timeoutMs: LONG_MS })
            .then(() => say(tr(`Deleted "${nameOf(chosen)}" (${sizeText(chosen.bytes)}).`, `已删除“${nameOf(chosen)}”（${sizeText(chosen.bytes)}）。`)))
            .catch((failure) => say(tr(`"${nameOf(chosen)}" was not deleted: ${errorText(failure)}`, `“${nameOf(chosen)}”未删除：${errorText(failure)}`))).finally(reload);
        }}
      />
    );
  }
  if (chosen) {
    return (
      <Picker
        key={chosen.id}
        title={`${nameOf(chosen)} · ${sizeText(chosen.bytes)}`}
        items={[
          { label: tr('Delete it', '删除它'), value: 'delete' as const },
          { label: chosen.archived ? tr('Take it out of the archive', '取消归档') : tr('Archive it', '归档'), description: tr('frees no space', '不释放空间'), value: 'archive' as const },
          { label: tr('Back', '返回'), value: 'back' as const },
        ]}
        onSelect={({ value }) => {
          if (value === 'delete') { setDeleting(true); return; }
          setChosen(null);
          if (value === 'back') return;
          const verb = chosen.archived ? 'unarchive' : 'archive';
          workerJson(`/api/sessions/${verb}`, { method: 'POST', body: { session_id: chosen.id } })
            .then(() => say(chosen.archived ? tr(`"${nameOf(chosen)}" is out of the archive.`, `“${nameOf(chosen)}”已取消归档。`) : tr(`Archived "${nameOf(chosen)}". It still takes ${sizeText(chosen.bytes)}.`, `已归档“${nameOf(chosen)}”。它仍占用 ${sizeText(chosen.bytes)}。`)))
            .catch((failure) => say(tr(`"${nameOf(chosen)}" was not changed: ${errorText(failure)}`, `“${nameOf(chosen)}”未更改：${errorText(failure)}`))).finally(reload);
        }}
        onCancel={() => setChosen(null)}
      />
    );
  }
  return (
    <Picker
      key="conversations"
      title={data.total > data.rows.length ? tr(`Conversations by size · the largest ${data.rows.length} of ${data.total}`, `按大小排列的会话 · 最大的 ${data.rows.length} 个，共 ${data.total} 个`) : tr('Conversations by size', '按大小排列的会话')}
      items={data.rows.map((one) => ({
        label: `${sizeText(one.bytes).padStart(9)}  ${nameOf(one)}`, description: one.archived ? tr('archived', '已归档') : '', value: one, keywords: one.id,
      }))}
      labelShare={0.8}
      onSelect={({ value }) => setChosen(value)}
      onCancel={back}
    />
  );
}

export function StoragePanel({ say, close, sendRecording }: PanelProps & { sendRecording: SendsRecording }) {
  const { data, error, loading, reload } = useLoaded((signal) => workerJson<Storage>('/api/storage', { signal }));
  const [chosen, setChosen] = useState<Category | null>(null);
  const [showing, setShowing] = useState<'kinds' | 'conversations' | 'recordings'>('kinds');
  const [working, setWorking] = useState('');
  const asked = useRef(false);
  const measure = () => {
    asked.current = true;
    workerJson('/api/storage/measure', { method: 'POST' })
      .catch((failure) => say(tr(`Not measured: ${errorText(failure)}`, `未能统计：${errorText(failure)}`))).finally(reload);
  };
  const cancel = () => {
    workerJson('/api/storage/measure/cancel', { method: 'POST' }).catch(() => { /* it ended by itself */ }).finally(reload);
  };
  const running = data?.running ?? null;
  const due = !!data && data.old && !running && !data.failed;
  useEffect(() => { if (due && !asked.current) measure(); });
  useEffect(() => {
    if (!running || loading) return undefined;
    const timer = setTimeout(reload, FOLLOW_MS);
    return () => clearTimeout(timer);
  }, [running, loading, reload]);

  if (working) return <PanelNote title={tr("Storage", '存储')} lines={[working]} onClose={close} />;
  if (!data) {
    return error && !loading
      ? <PanelNote title={tr("Storage", '存储')} tone="error" lines={[tr(`Not read: ${error}`, `未能读取：${error}`)]} onClose={close} onRetry={reload} />
      : <PanelNote title={tr("Storage", '存储')} lines={[tr('Loading…', '正在加载…')]} onClose={close} />;
  }
  if (showing === 'conversations') return <ConversationsBySize say={say} close={close} back={() => { setShowing('kinds'); reload(); }} />;
  if (showing === 'recordings') return <RecordingsList say={say} close={close} send={sendRecording} back={() => { setShowing('kinds'); reload(); }} />;
  if (data.measured_at === null) {
    if (data.failed && !running) return <PanelNote title={tr("Storage", '存储')} tone="error" lines={[failureText(data.failed)]} onClose={close} onRetry={measure} />;
    if (!running && asked.current && !loading) return <PanelNote title={tr("Storage", '存储')} lines={[tr('Nothing has been measured yet.', '尚未统计。')]} onClose={close} onRetry={measure} />;
    return (
      <Picker
        key="first"
        title={measuringText(running ?? {})}
        items={[{ label: tr('Close', '关闭'), description: tr('it goes on', '操作会继续进行'), value: 'close' as const }, { label: tr('Stop measuring', '停止统计'), value: 'cancel' as const }]}
        onSelect={({ value }) => {
          if (value === 'close') close(); else cancel();
        }}
        onCancel={close}
      />
    );
  }
  if (chosen) {
    if (!chosen.clearable) {
      return <PanelNote title={`${labelOf(chosen)} · ${sizeText(chosen.bytes)}`} lines={[aboutOf(chosen), ...(chosen.loses ? [tr('There is nothing to clear.', '没有可清除的内容。')] : [])]} onClose={() => setChosen(null)} />;
    }
    return (
      <Confirm
        title={tr(`Clear ${sizeText(chosen.clearable)} of ${chosen.label}? ${chosen.about} ${chosen.loses}`, `清除${chosen.label_zh}中的 ${sizeText(chosen.clearable)}？${chosen.about_zh}${chosen.loses_zh}`)}
        yesLabel={tr("Clear", '清除')} noLabel={tr("Cancel", '取消')} defaultYes={false}
        onCancel={() => setChosen(null)}
        onConfirm={() => {
          setChosen(null);
          setWorking(tr(`Clearing ${chosen.label}. It goes on when you close this.`, `正在清除${chosen.label_zh}。关闭此面板后仍会继续。`));
          workerJson<{ freed: number; left: number }>(`/api/storage/${chosen.id}/clear`, { method: 'POST', timeoutMs: LONG_MS })
            .then((done) => say(clearedText(labelOf(chosen), done)))
            .catch((failure) => say(tr(`${chosen.label}: not cleared. ${errorText(failure)}`, `${chosen.label_zh}：未清除。${errorText(failure)}`)))
            .finally(() => { setWorking(''); reload(); });
        }}
      />
    );
  }
  const age = agoText(tr, data.measured_at);
  const items: PickerItem<Choice>[] = [
    ...data.categories.filter((one) => one.bytes > 0).map((one) => ({
      label: `${sizeText(one.bytes).padStart(9)}  ${labelOf(one)}`,
      description: one.clearable ? tr(`${sizeText(one.clearable)} can be cleared`, `可清除 ${sizeText(one.clearable)}`) : '',
      value: one,
    })),
    ...(data.conversations ? [{ label: tr('Conversations by size', '按大小排列的会话'), description: tr('archive or delete single ones', '归档或删除单个会话'), value: 'conversations' as const }] : []),
    { label: tr('Recordings of tasks', '任务录制'), description: tr('use or delete single ones', '使用或删除单个录制'), value: 'recordings' as const },
    ...(running
      ? [{ label: tr('Stop measuring', '停止统计'), description: measuringText(running), value: 'cancel' as const }]
      : [{ label: tr('Measure again', '重新统计'), description: data.failed ? failureText(data.failed) : [
        tr(`measured ${age}`, `${age}统计`),
        data.unreadable ? tr(`${data.unreadable} folders could not be read`, `有 ${data.unreadable} 个文件夹无法读取`) : '',
      ].filter(Boolean).join(' · '), value: 'measure' as const }]),
  ];
  return (
    <Picker
      key="list"
      title={tr(`Storage · ${sizeText(data.total)} in ${plainText(data.directory)}${data.disk ? ` · ${diskLine(data.disk)}` : ''}`, `存储 · ${plainText(data.directory)} 中共 ${sizeText(data.total)}${data.disk ? ` · ${diskLine(data.disk)}` : ''}`)}
      items={items}
      labelShare={0.6}
      onSelect={({ value }) => {
        if (value === 'measure') measure(); else if (value === 'cancel') cancel(); else if (value === 'conversations' || value === 'recordings') setShowing(value);
        else setChosen(value);
      }}
      onCancel={close}
    />
  );
}
