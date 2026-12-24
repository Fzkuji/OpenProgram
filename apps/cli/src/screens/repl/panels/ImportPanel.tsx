/**
 * /import: the setup of other agents on this computer
 * (openprogram/operations/app_import). What is not here yet is ticked; secrets
 * are copied only when the person says so. The words after /import (all, an
 * app, history, undo) are the Worker's own command (app_import/command.py).
 */
import React, { useState } from 'react';
import stripAnsi from 'strip-ansi';
import { Picker } from '../../../components/Picker.js';
import { MultiSelect } from '../../../ui/MultiSelect.js';
import { errorText, plainText, useLoaded, workerJson } from '../../../utils/workerApi.js';
import { PanelNote, type PanelProps } from './panel.js';

interface ImportItem {
  id: string; app_label: string; kind: string; name: string; detail: string;
  /** The project it is for; empty for every project. */
  folder?: string;
  secrets: string[]; missing: string[]; notes: Array<{ code: string } & Record<string, unknown>>;
  state: string; same_as: string; suggested: boolean;
  /** What is called differently here: the item itself, or parts of a plugin. */
  renamed?: Renamed[];
}
interface Renamed { from: string; to: string }
interface ImportScan {
  items: ImportItem[]; unreadable: Array<{ app_label: string; path: string }>;
  /** What is there and has no counterpart here. */
  left_out?: Array<{ app_label: string; count: number; reason: string }>;
}
interface ImportOutcome {
  results: Array<{ id: string; status: string; target?: string; error?: string; renamed?: Renamed[] }>;
  servers: string[];
  /** Names the import, which can be taken back. */
  run?: string | null;
}

const KINDS: Record<string, string> = {
  mcp: 'MCP servers', skill: 'Skills', command: 'Commands', plugin: 'Plugins', hook: 'Hooks',
  instructions: 'Instructions', rule_file: 'Rule files', memory: 'Memories', setting: 'Settings',
};
const SETTINGS: Record<string, string> = {
  output_style: 'Output style: {}', active_output_style: 'Use the output style {}', vim_mode: 'Vim mode in the input',
  permission_deny: 'Commands and tools never allowed', permission_ask: 'Commands and tools to ask about',
  permission_allow: 'Commands and tools allowed without asking',
  permission_mode: 'Default permission mode: {}', model: 'New conversations start on {}',
};
const LEFT_OUT: Record<string, string> = {
  hook_kind: 'hooks for events or of types OpenProgram does not have',
  plugin: 'plugins with nothing OpenProgram can use',
  rule: 'permission rules without a counterpart here',
};
/** Memories never take a secret along: they are read into every prompt. */
const offersSecrets = (item: ImportItem): boolean => item.secrets.length > 0 && item.kind !== 'memory';
/** Copying and indexing many memories takes a while on a slow disk. */
const LONG_MS = 600_000;

function noteText(note: ImportItem['notes'][number]): string {
  switch (note.code) {
    case 'renamed': return `added as ${note.name}, the name is taken`;
    case 'own_name': return `added as ${note.name}, OpenProgram uses the name itself`;
    case 'same_name': return `added as ${note.name}, another one in this list has the name`;
    case 'edited': return 'the copy here was edited; an update replaces it';
    case 'removed_here': return 'imported before and removed here';
    case 'plugin_taken': return 'another plugin of this name is installed; uninstall it first';
    case 'rule_files': return 'applies to the files it names';
    case 'rule_described': return 'read when its description fits the task';
    case 'replaces': return `replaces ${note.value}`;
    case 'cwd': return `was started in ${note.folder}`;
    case 'off': return 'switched off there, and here';
    case 'sign_in': return 'may need a sign-in: /mcp shows it';
    case 'extension': return 'runs from Claude Desktop’s own folder, and stops working when the extension is removed there';
    case 'size': return `AGENTS.md grows to ${note.kilobytes} KB; ${note.limit} KB of all instructions reach the model`;
    case 'rules': return (note.rules as string[]).join(', ') + (note.left_out ? `; ${note.left_out} without a counterpart here are not copied` : '');
    default: return '';
  }
}

const renamedText = (rows: Renamed[] = []): string[] => rows.map(({ from, to }) => plainText(`${from} is ${to} here`));

const titleOf = (item: ImportItem): string => plainText(
  item.kind === 'setting' ? (SETTINGS[item.detail] ?? '{}').replace('{}', item.name) : item.name, 80);

/** `picked` holds the ids ticked before, when the person comes back to the list. */
export function importOptions(items: ImportItem[], picked?: ReadonlySet<string>) {
  return items.filter((item) => item.state !== 'present').map((item) => ({
    label: `${item.app_label} · ${KINDS[item.kind] ?? item.kind} · ${titleOf(item)}`,
    description: plainText([
      item.state === 'update' ? 'changed there since the last import' : '',
      item.folder ? `for ${item.folder}` : '',
      item.secrets.length ? `secrets: ${item.secrets.join(', ')}` : '',
      item.missing.length ? `no value here: ${item.missing.join(', ')}` : '',
      item.same_as ? `the same as in ${item.same_as}` : '',
      ...item.notes.map(noteText),
      // Its parts have no note each.
      ...(item.kind === 'plugin' ? renamedText(item.renamed) : []),
      item.kind === 'setting' ? '' : item.detail,
    ].filter(Boolean).join(' · ')),
    value: item,
    initiallyChecked: picked ? picked.has(item.id) : item.suggested,
  }));
}

/** What the import did, and what is left for the person to do. */
export function outcomeText(outcome: ImportOutcome, items: ImportItem[], withSecrets: boolean): string {
  const added = outcome.results.filter((one) => one.status === 'added' || one.status === 'updated');
  const lines = [`Imported ${added.length}.`];
  for (const { id, error } of outcome.results.filter((one) => one.status === 'failed')) {
    lines.push(`Not imported: ${id}: ${plainText(error)}`);
  }
  lines.push(...added.flatMap((one) => renamedText(one.renamed)).map((said) => `${said}.`));
  for (const { id, target } of added) {
    const item = items.find((one) => one.id === id);
    if (item?.kind !== 'mcp') continue;
    const needs = [...new Set([...(withSecrets ? [] : item.secrets), ...item.missing])];
    if (needs.length) {
      lines.push(`${target} is switched off until it has ${needs.join(', ')}: /mcp edit ${target} env ${needs[0]}=VALUE, then /mcp enable ${target}`);
    }
  }
  if (outcome.run) lines.push('/import undo takes it back.');
  if (outcome.servers.length) lines.push(`Starting ${outcome.servers.join(', ')}. /mcp shows them.`);
  return lines.join('\n');
}

interface Preview { parts: Array<{ name: string; text: string; cut: boolean; diff: string }>; more: number }
const PREVIEW_LINES = 60;

/** What one item would bring; for an update, the difference to what is here. Secrets come hidden. */
export function previewText(item: ImportItem, { parts, more }: Preview): string {
  const lines = parts.flatMap(({ name, text, diff, cut }) => [
    `── ${plainText(name, 200)}`, ...stripAnsi(diff || text).trimEnd().split(/\r?\n/), ...(cut ? ['…'] : []),
  ]);
  const left = lines.length - PREVIEW_LINES;
  return [
    `${item.app_label} · ${KINDS[item.kind] ?? item.kind} · ${titleOf(item)}`, ...lines.slice(0, PREVIEW_LINES),
    ...(left > 0 ? [`… ${left} more lines. All of it: openprogram import --show "${item.id}"`] : []),
    ...(more ? [`${more} more files.`] : []),
  ].join('\n');
}

export function ImportPanel({ say, close }: PanelProps) {
  const { data, error, loading, reload } = useLoaded((signal) => workerJson<ImportScan>('/api/app-import', { signal, timeoutMs: 60_000 }));
  const [chosen, setChosen] = useState<ImportItem[] | null>(null);
  const [picked, setPicked] = useState<ReadonlySet<string>>();
  const [working, setWorking] = useState(false);
  const title = 'Import from other apps';

  if (!data) {
    return error && !loading
      ? <PanelNote title={title} tone="error" lines={[`Not read: ${error}`]} onClose={close} onRetry={reload} />
      : <PanelNote title={title} lines={['Looking for Claude Code, Claude Desktop, Codex, Cursor, Antigravity and Hermes…']} onClose={close} />;
  }
  if (working) return <PanelNote title={title} lines={['Importing. It goes on when you close this.']} onClose={close} />;

  const bring = (items: ImportItem[], withSecrets: boolean) => {
    setWorking(true);
    workerJson<ImportOutcome>('/api/app-import', {
      method: 'POST', timeoutMs: LONG_MS,
      body: { items: items.map((item) => item.id), with_secrets: withSecrets ? items.filter(offersSecrets).map((item) => item.id) : [] },
    }).then((outcome) => say(outcomeText(outcome, items, withSecrets)))
      .catch((failure) => say(`Nothing was imported: ${errorText(failure)}`))
      .finally(close);
  };
  if (chosen) {
    const names = [...new Set(chosen.filter(offersSecrets).flatMap((item) => item.secrets))];
    return (
      <Picker
        title={`They use secrets: ${names.join(', ')}`}
        items={[
          { label: 'Leave the secrets out', description: 'servers that need one stay off until you enter it', value: false },
          { label: 'Copy the secrets too', description: 'into this computer’s OpenProgram settings', value: true },
        ]}
        onSelect={({ value }) => bring(chosen, value)}
        onCancel={() => setChosen(null)}
      />
    );
  }
  const options = importOptions(data.items, picked);
  const unreadable = [
    ...data.unreadable.map((file) => `Could not read ${plainText(file.path || file.app_label)}`),
    ...(data.left_out ?? []).map(({ app_label, count, reason }) => `Not listed, ${app_label}: ${count} ${LEFT_OUT[reason] ?? reason}`),
  ];
  if (!options.length) {
    return (
      <PanelNote
        title={title}
        lines={[data.items.length ? 'Everything found is here already.' : 'None of these apps has anything to bring over.',
          ...unreadable, 'Conversations: openprogram sessions import']}
        onClose={close}
      />
    );
  }
  return (
    <MultiSelect
      title={[title, ...unreadable].join(' · ')}
      options={options}
      onShow={(item) => {
        workerJson<Preview>('/api/app-import/preview', { method: 'POST', body: { id: item.id } })
          .then((preview) => say(previewText(item, preview)), (failure) => say(`Not shown: ${errorText(failure)}`));
      }}
      onSubmit={(items) => {
        if (!items.length) close();
        else if (items.some(offersSecrets)) { setPicked(new Set(items.map((item) => item.id))); setChosen(items); }
        else bring(items, false);
      }}
      onCancel={close}
    />
  );
}
