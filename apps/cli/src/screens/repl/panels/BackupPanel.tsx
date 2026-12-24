/**
 * /backup: the archives of this profile, a new one, and the restore of one
 * (openprogram/interfaces/server/routes/settings/backups.py). While one is
 * made, also by the schedule, the panel shows how far it is and can cancel it;
 * otherwise it says why the last one failed. The Worker
 * restarts for a restore and carries it out before it opens anything; this
 * terminal connects again and says how it ended.
 */
import React, { useEffect, useState } from 'react';
import { Picker, type PickerItem } from '../../../components/Picker.js';
import { Confirm } from '../../../ui/Confirm.js';
import { errorText, plainText, useLoaded, workerJson } from '../../../utils/workerApi.js';
import { PanelNote, type PanelProps } from './panel.js';
import { tr } from '../../../i18n.js';

interface Backup { name: string; size: number; created_at: number; kind: string }
interface RestoreResult { id: string; ok: boolean; error?: string; safety?: string; previous_state?: boolean }
interface Running { kind: string; phase?: 'writing' | 'checking'; done?: number; total?: number }
interface LastBackup { kind: string; started_at: number; finished_at: number | null; ok: boolean; code?: string; error?: string }
interface Backups {
  backups: Backup[]; directory: string; automatic: string; last_restore: RestoreResult | null;
  running?: Running | null; last_backup?: LastBackup | null; folder_error?: string | null;
}
type Choice = 'create' | 'create-with-keys' | 'why' | Backup;

const KINDS: Record<string, string> = {
  get auto() { return tr('automatic', '自动'); }, get 'with-keys'() { return tr('with keys and sign-ins', '含密钥和登录信息'); }, get 'pre-restore'() { return tr('before a restore', '恢复前'); }, get uploaded() { return tr('uploaded', '上传的'); }, manual: '',
};
/** Writing or unpacking a large archive takes minutes. */
const LONG_MS = 20 * 60_000;
const FOLLOW_MS = 1000;

export function sizeText(bytes: number): string {
  const units = ['B', 'KB', 'MB', 'GB'];
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) { value /= 1024; unit += 1; }
  return `${unit ? value.toFixed(1) : value} ${units[unit]}`;
}

const pad = (n: number) => String(n).padStart(2, '0');
const whenText = (seconds: number): string => {
  const at = new Date(seconds * 1000);
  return `${at.getFullYear()}-${pad(at.getMonth() + 1)}-${pad(at.getDate())} ${pad(at.getHours())}:${pad(at.getMinutes())}`;
};

export function runningText({ kind, phase, done = 0, total = 0 }: Running): string {
  const whose = kind === 'auto' ? tr('The automatic backup is being made', '正在创建自动备份') : tr('A backup is being made', '正在创建备份');
  if (!phase || !total) return `${whose}.`;
  return `${whose}: ${phase === 'checking' ? tr('checking the file', '正在检查文件') : tr('writing', '正在写入')}, ${Math.min(100, Math.floor(100 * done / total))}%.`;
}

/** Why the last backup was not made; nothing after one that was, or that somebody cancelled. */
export function failedText(last: LastBackup | null | undefined): string {
  if (!last || last.ok || last.code === 'cancelled') return '';
  return `${whenText(last.finished_at ?? last.started_at)}${last.kind === 'auto' ? tr(', automatic', '，自动') : ''}: ${plainText(last.error)}`;
}

export function restoreText(result: RestoreResult | null, name: string): string {
  if (!result) return tr('The restore gave no result in time. Restart OpenProgram and look at /backup again.', '恢复没有及时返回结果。请重启 OpenProgram，然后再次查看 /backup。');
  if (result.ok) return tr(`Restored ${name}. The state before it is kept in ${result.safety ?? tr('a backup of its own', '另一个备份')}. Use /resume to open a conversation.`, `已恢复 ${name}。恢复前的状态保存在${result.safety ?? tr('a backup of its own', '另一个备份')}中。用 /resume 打开会话。`);
  const reason = plainText(result.error);
  return result.previous_state === false
    ? tr(`The restore failed and the earlier state could not be put back whole. It is in the backup ${result.safety ?? ''}. ${reason}`, `恢复失败，且之前的状态未能完整还原。它保存在备份 ${result.safety ?? ''} 中。${reason}`)
    : tr(`The restore failed. Nothing was changed. ${reason}`, `恢复失败，未做任何更改。${reason}`);
}

/** The outcome of restore `id`; the Worker is away for part of the wait. */
export async function waitForRestore(id: string, lookMs = 1500, waitMs = LONG_MS): Promise<RestoreResult | null> {
  const until = Date.now() + waitMs;
  while (Date.now() < until) {
    await new Promise((resolve) => setTimeout(resolve, lookMs));
    const last = await workerJson<Backups>('/api/backups').then((reply) => reply.last_restore, () => null);
    if (last?.id === id) return last;
  }
  return null;
}

export function BackupPanel({ say, close }: PanelProps) {
  const { data, error, loading, reload } = useLoaded((signal) => workerJson<Backups>('/api/backups', { signal }));
  const [chosen, setChosen] = useState<Backup | null>(null);
  const [asking, setAsking] = useState<'restore' | 'delete' | null>(null);
  const [working, setWorking] = useState('');
  const [why, setWhy] = useState(false);
  const running = data?.running ?? null;
  const following = running !== null || working !== '';
  useEffect(() => {
    // After each answer: a new read ends the one before it.
    if (!following || loading) return undefined;
    const timer = setTimeout(reload, FOLLOW_MS);
    return () => clearTimeout(timer);
  }, [following, loading, reload]);

  if (running) {
    return (
      <Picker
        key="running"
        title={runningText(running)}
        items={[
          { label: tr('Close', '关闭'), description: tr('it goes on', '操作会继续进行'), value: 'close' as const },
          { label: tr('Cancel the backup', '取消备份'), value: 'cancel' as const },
        ]}
        onSelect={({ value }) => {
          if (value === 'close') { close(); return; }
          workerJson('/api/backups/cancel', { method: 'POST' })
            .catch((failure) => say(tr(`The backup was not cancelled: ${errorText(failure)}`, `备份未取消：${errorText(failure)}`))).finally(reload);
        }}
        onCancel={close}
      />
    );
  }
  if (working) return <PanelNote title={tr("Backup", '备份')} lines={[working]} onClose={close} />;
  if (!data) {
    return error && !loading
      ? <PanelNote title={tr("Backup", '备份')} tone="error" lines={[tr(`Not read: ${error}`, `未能读取：${error}`)]} onClose={close} />
      : <PanelNote title={tr("Backup", '备份')} lines={[tr('Loading…', '正在加载…')]} onClose={close} />;
  }

  if (data.folder_error) return <PanelNote title={tr("Backup", '备份')} tone="error" lines={[plainText(data.folder_error)]} onClose={close} onRetry={reload} />;
  const failed = failedText(data.last_backup);
  if (why) return <PanelNote title={tr("The last backup was not made", '上次备份未完成')} tone="error" lines={[failed]} onClose={() => setWhy(false)} />;

  const create = (withKeys: boolean) => {
    setWorking(tr('Making the backup. It goes on when you close this.', '正在创建备份。关闭此面板后仍会继续。'));
    workerJson<Backup>('/api/backups', { method: 'POST', body: { include_credentials: withKeys }, timeoutMs: LONG_MS })
      .then((made) => say(tr(`Backup made: ${made.name} (${sizeText(made.size)}) in ${data.directory}`, `备份已创建：${made.name}（${sizeText(made.size)}），位于 ${data.directory}`)
        + (withKeys ? tr('\nIt holds your keys and sign-ins in plain text. Keep it where only you can read it.', ' 其中以明文包含你的密钥和登录信息。请保存在只有你能读取的位置。') : '')))
      .catch((failure) => say(tr(`No backup was made: ${errorText(failure)}`, `未创建备份：${errorText(failure)}`)))
      .finally(() => { setWorking(''); reload(); });
  };
  if (chosen && asking) {
    const { name } = chosen;
    const isRestore = asking === 'restore';
    return (
      <Confirm
        title={isRestore
          ? tr(`Restore ${name}? OpenProgram restarts and what runs now is stopped. The present state is backed up first.`, `恢复 ${name}？OpenProgram 会重启，正在运行的内容会停止。会先备份当前状态。`)
          : tr(`Delete ${name}? It cannot be brought back.`, `删除 ${name}？删除后无法恢复。`)}
        yesLabel={isRestore ? tr('Restore and restart', '恢复并重启') : tr('Delete', '删除')}
        noLabel={tr("Cancel", '取消')}
        defaultYes={false}
        onCancel={() => setAsking(null)}
        onConfirm={() => {
          setAsking(null);
          setChosen(null);
          const path = `/api/backups/${encodeURIComponent(name)}`;
          if (!isRestore) {
            workerJson(path, { method: 'DELETE' }).then(() => say(tr(`Deleted the backup ${name}.`, `已删除备份 ${name}。`)))
              .catch((failure) => say(tr(`${name} was not deleted: ${errorText(failure)}`, `${name} 未删除：${errorText(failure)}`))).finally(reload);
            return;
          }
          close();
          workerJson<{ id: string }>(`${path}/restore`, { method: 'POST', timeoutMs: LONG_MS })
            .then(async ({ id }) => {
              say(tr(`OpenProgram restarts to restore ${name}.`, `OpenProgram 正在重启以恢复 ${name}。`));
              say(restoreText(await waitForRestore(id), name));
            })
            .catch((failure) => say(tr(`${name} was not restored: ${errorText(failure)}`, `${name} 未恢复：${errorText(failure)}`)));
        }}
      />
    );
  }
  if (chosen) {
    return (
      <Picker
        key={chosen.name}
        title={chosen.name}
        items={[
          { label: tr('Restore it', '恢复它'), description: tr('OpenProgram restarts', 'OpenProgram 会重启'), value: 'restore' as const },
          { label: tr('Delete it', '删除它'), value: 'delete' as const },
          { label: tr('Back', '返回'), value: 'back' as const },
        ]}
        onSelect={({ value }) => { if (value === 'back') setChosen(null); else setAsking(value); }}
        onCancel={() => setChosen(null)}
      />
    );
  }
  const items: PickerItem<Choice>[] = [
    { label: tr('Make a backup now', '立即创建备份'), description: tr('without keys and sign-ins', '不含密钥和登录信息'), value: 'create' },
    { label: tr('Make a backup with keys and sign-ins', '创建包含密钥和登录信息的备份'), description: tr('for moving to another computer; they are in plain text', '用于迁移到另一台电脑；以明文保存'), value: 'create-with-keys' },
    ...(failed ? [{ label: tr('The last backup was not made', '上次备份未完成'), description: failed, value: 'why' as const }] : []),
    ...data.backups.map((one) => ({
      label: `${whenText(one.created_at)}  ${sizeText(one.size)}`,
      description: [KINDS[one.kind] ?? one.kind, one.name].filter(Boolean).join(' · '),
      value: one, section: tr('Backups', '备份'), keywords: one.name,
    })),
  ];
  return (
    <Picker
      key="list"
      title={tr(`Backup · automatic: ${plainText(data.automatic) || 'off'}`, `备份 · 自动：${plainText(data.automatic) || 'off'}`)}
      items={items}
      labelShare={0.45}
      onSelect={({ value }) => {
        if (value === 'why') setWhy(true);
        else if (typeof value === 'string') create(value === 'create-with-keys');
        else setChosen(value);
      }}
      onCancel={close}
    />
  );
}
