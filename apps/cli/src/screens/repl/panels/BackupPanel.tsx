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
  auto: 'automatic', 'with-keys': 'with keys and sign-ins', 'pre-restore': 'before a restore', uploaded: 'uploaded', manual: '',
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
  const whose = kind === 'auto' ? 'The automatic backup is being made' : 'A backup is being made';
  if (!phase || !total) return `${whose}.`;
  return `${whose}: ${phase === 'checking' ? 'checking the file' : 'writing'}, ${Math.min(100, Math.floor(100 * done / total))}%.`;
}

/** Why the last backup was not made; nothing after one that was, or that somebody cancelled. */
export function failedText(last: LastBackup | null | undefined): string {
  if (!last || last.ok || last.code === 'cancelled') return '';
  return `${whenText(last.finished_at ?? last.started_at)}${last.kind === 'auto' ? ', automatic' : ''}: ${plainText(last.error)}`;
}

export function restoreText(result: RestoreResult | null, name: string): string {
  if (!result) return 'The restore gave no result in time. Restart OpenProgram and look at /backup again.';
  if (result.ok) return `Restored ${name}. The state before it is kept in ${result.safety ?? 'a backup of its own'}. Use /resume to open a conversation.`;
  const reason = plainText(result.error);
  return result.previous_state === false
    ? `The restore failed and the earlier state could not be put back whole. It is in the backup ${result.safety ?? ''}. ${reason}`
    : `The restore failed. Nothing was changed. ${reason}`;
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
          { label: 'Close', description: 'it goes on', value: 'close' as const },
          { label: 'Cancel the backup', value: 'cancel' as const },
        ]}
        onSelect={({ value }) => {
          if (value === 'close') { close(); return; }
          workerJson('/api/backups/cancel', { method: 'POST' })
            .catch((failure) => say(`The backup was not cancelled: ${errorText(failure)}`)).finally(reload);
        }}
        onCancel={close}
      />
    );
  }
  if (working) return <PanelNote title="Backup" lines={[working]} onClose={close} />;
  if (!data) {
    return error && !loading
      ? <PanelNote title="Backup" tone="error" lines={[`Not read: ${error}`]} onClose={close} />
      : <PanelNote title="Backup" lines={['Loading…']} onClose={close} />;
  }

  if (data.folder_error) return <PanelNote title="Backup" tone="error" lines={[plainText(data.folder_error)]} onClose={close} onRetry={reload} />;
  const failed = failedText(data.last_backup);
  if (why) return <PanelNote title="The last backup was not made" tone="error" lines={[failed]} onClose={() => setWhy(false)} />;

  const create = (withKeys: boolean) => {
    setWorking('Making the backup. It goes on when you close this.');
    workerJson<Backup>('/api/backups', { method: 'POST', body: { include_credentials: withKeys }, timeoutMs: LONG_MS })
      .then((made) => say(`Backup made: ${made.name} (${sizeText(made.size)}) in ${data.directory}`
        + (withKeys ? '\nIt holds your keys and sign-ins in plain text. Keep it where only you can read it.' : '')))
      .catch((failure) => say(`No backup was made: ${errorText(failure)}`))
      .finally(() => { setWorking(''); reload(); });
  };
  if (chosen && asking) {
    const { name } = chosen;
    const isRestore = asking === 'restore';
    return (
      <Confirm
        title={isRestore
          ? `Restore ${name}? OpenProgram restarts and what runs now is stopped. The present state is backed up first.`
          : `Delete ${name}? It cannot be brought back.`}
        yesLabel={isRestore ? 'Restore and restart' : 'Delete'}
        noLabel="Cancel"
        defaultYes={false}
        onCancel={() => setAsking(null)}
        onConfirm={() => {
          setAsking(null);
          setChosen(null);
          const path = `/api/backups/${encodeURIComponent(name)}`;
          if (!isRestore) {
            workerJson(path, { method: 'DELETE' }).then(() => say(`Deleted the backup ${name}.`))
              .catch((failure) => say(`${name} was not deleted: ${errorText(failure)}`)).finally(reload);
            return;
          }
          close();
          workerJson<{ id: string }>(`${path}/restore`, { method: 'POST', timeoutMs: LONG_MS })
            .then(async ({ id }) => {
              say(`OpenProgram restarts to restore ${name}.`);
              say(restoreText(await waitForRestore(id), name));
            })
            .catch((failure) => say(`${name} was not restored: ${errorText(failure)}`));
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
          { label: 'Restore it', description: 'OpenProgram restarts', value: 'restore' as const },
          { label: 'Delete it', value: 'delete' as const },
          { label: 'Back', value: 'back' as const },
        ]}
        onSelect={({ value }) => { if (value === 'back') setChosen(null); else setAsking(value); }}
        onCancel={() => setChosen(null)}
      />
    );
  }
  const items: PickerItem<Choice>[] = [
    { label: 'Make a backup now', description: 'without keys and sign-ins', value: 'create' },
    { label: 'Make a backup with keys and sign-ins', description: 'for moving to another computer; they are in plain text', value: 'create-with-keys' },
    ...(failed ? [{ label: 'The last backup was not made', description: failed, value: 'why' as const }] : []),
    ...data.backups.map((one) => ({
      label: `${whenText(one.created_at)}  ${sizeText(one.size)}`,
      description: [KINDS[one.kind] ?? one.kind, one.name].filter(Boolean).join(' · '),
      value: one, section: 'Backups', keywords: one.name,
    })),
  ];
  return (
    <Picker
      key="list"
      title={`Backup · automatic: ${plainText(data.automatic) || 'off'}`}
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
