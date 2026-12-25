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
import { tr } from '../../../i18n.js';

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
  get mcp() { return tr('MCP servers', 'MCP 服务器'); }, get skill() { return tr('Skills', '技能'); }, get command() { return tr('Commands', '命令'); }, get plugin() { return tr('Plugins', '插件'); }, get hook() { return tr('Hooks', 'Hooks'); },
  get instructions() { return tr('Instructions', '指令'); }, get rule_file() { return tr('Rule files', '规则文件'); }, get memory() { return tr('Memories', '记忆'); }, get setting() { return tr('Settings', '设置'); },
};
const SETTINGS: Record<string, string> = {
  get output_style() { return tr('Output style: {}', '输出风格：{}'); }, get active_output_style() { return tr('Use the output style {}', '使用输出风格 {}'); }, get vim_mode() { return tr('Vim mode in the input', '输入框的 Vim 模式'); },
  get permission_deny() { return tr('Commands and tools never allowed', '从不允许的命令和工具'); }, get permission_ask() { return tr('Commands and tools to ask about', '需要询问的命令和工具'); },
  get permission_allow() { return tr('Commands and tools allowed without asking', '无需询问即可使用的命令和工具'); },
  get permission_mode() { return tr('Default permission mode: {}', '默认权限模式：{}'); }, get model() { return tr('New conversations start on {}', '新会话使用 {}'); },
};
const LEFT_OUT: Record<string, string> = {
  get hook_kind() { return tr('hooks for events or of types OpenProgram does not have', '事件或类型在 OpenProgram 中不存在的 hook'); },
  get plugin() { return tr('plugins with nothing OpenProgram can use', '不含 OpenProgram 可用内容的插件'); },
  get rule() { return tr('permission rules without a counterpart here', '在这里没有对应项的权限规则'); },
};
/** Memories never take a secret along: they are read into every prompt. */
const offersSecrets = (item: ImportItem): boolean => item.secrets.length > 0 && item.kind !== 'memory';
/** Copying and indexing many memories takes a while on a slow disk. */
const LONG_MS = 600_000;

function noteText(note: ImportItem['notes'][number]): string {
  switch (note.code) {
    case 'renamed': return tr(`added as ${note.name}, the name is taken`, `名称已被占用，添加为 ${note.name}`);
    case 'own_name': return tr(`added as ${note.name}, OpenProgram uses the name itself`, `OpenProgram 自己使用该名称，添加为 ${note.name}`);
    case 'same_name': return tr(`added as ${note.name}, another one in this list has the name`, `此列表中另一项使用该名称，添加为 ${note.name}`);
    case 'edited': return tr('the copy here was edited; an update replaces it', '这里的副本已被编辑；更新会替换它');
    case 'removed_here': return tr('imported before and removed here', '以前导入过，后来在这里移除');
    case 'plugin_taken': return tr('another plugin of this name is installed; uninstall it first', '已安装同名的另一个插件；请先卸载');
    case 'rule_files': return tr('applies to the files it names', '适用于它指定的文件');
    case 'rule_described': return tr('read when its description fits the task', '其说明与任务相符时读取');
    case 'replaces': return tr(`replaces ${note.value}`, `替换 ${note.value}`);
    case 'cwd': return tr(`was started in ${note.folder}`, `在 ${note.folder} 中启动`);
    case 'off': return tr('switched off there, and here', '在原应用中已停用，在这里也停用');
    case 'sign_in': return tr('may need a sign-in: /mcp shows it', '可能需要登录：/mcp 会显示');
    case 'extension': return tr('runs from Claude Desktop’s own folder, and stops working when the extension is removed there', '从 Claude Desktop 自己的文件夹运行；在那里移除该扩展后将无法使用');
    case 'size': return tr(`AGENTS.md grows to ${note.kilobytes} KB; ${note.limit} KB of all instructions reach the model`, `AGENTS.md 增大到 ${note.kilobytes} KB；所有指令中有 ${note.limit} KB 会提供给模型`);
    case 'rules': return (note.rules as string[]).join(', ') + (note.left_out ? tr(`; ${note.left_out} without a counterpart here are not copied`, `；${note.left_out} 项在这里没有对应项，未复制`) : '');
    default: return '';
  }
}

const renamedText = (rows: Renamed[] = []): string[] => rows.map(({ from, to }) => plainText(tr(`${from} is ${to} here`, `${from} 在这里是 ${to}`)));

const titleOf = (item: ImportItem): string => plainText(
  item.kind === 'setting' ? (SETTINGS[item.detail] ?? '{}').replace('{}', item.name) : item.name, 80);

/** `picked` holds the ids ticked before, when the person comes back to the list. */
export function importOptions(items: ImportItem[], picked?: ReadonlySet<string>) {
  return items.filter((item) => item.state !== 'present').map((item) => ({
    label: `${item.app_label} · ${KINDS[item.kind] ?? item.kind} · ${titleOf(item)}`,
    description: plainText([
      item.state === 'update' ? tr('changed there since the last import', '上次导入后在原应用中有更改') : '',
      item.folder ? tr(`for ${item.folder}`, `用于 ${item.folder}`) : '',
      item.secrets.length ? tr(`secrets: ${item.secrets.join(', ')}`, `机密：${item.secrets.join(', ')}`) : '',
      item.missing.length ? tr(`no value here: ${item.missing.join(', ')}`, `这里没有值：${item.missing.join(', ')}`) : '',
      item.same_as ? tr(`the same as in ${item.same_as}`, `与 ${item.same_as} 中的相同`) : '',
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
  const lines = [tr(`Imported ${added.length}.`, `已导入 ${added.length} 项。`)];
  for (const { id, error } of outcome.results.filter((one) => one.status === 'failed')) {
    lines.push(tr(`Not imported: ${id}: ${plainText(error)}`, `未导入：${id}：${plainText(error)}`));
  }
  lines.push(...added.flatMap((one) => renamedText(one.renamed)).map((said) => `${said}.`));
  for (const { id, target } of added) {
    const item = items.find((one) => one.id === id);
    if (item?.kind !== 'mcp') continue;
    const needs = [...new Set([...(withSecrets ? [] : item.secrets), ...item.missing])];
    if (needs.length) {
      lines.push(tr(`${target} is switched off until it has ${needs.join(', ')}: /mcp edit ${target} env ${needs[0]}=VALUE, then /mcp enable ${target}`, `${target} 在具有 ${needs.join(', ')} 之前保持停用：/mcp edit ${target} env ${needs[0]}=VALUE，然后 /mcp enable ${target}`));
    }
  }
  if (outcome.run) lines.push(tr('/import undo takes it back.', '/import undo 可撤销。'));
  if (outcome.servers.length) lines.push(tr(`Starting ${outcome.servers.join(', ')}. /mcp shows them.`, `正在启动 ${outcome.servers.join(', ')}。/mcp 可查看。`));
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
    ...(left > 0 ? [tr(`… ${left} more lines. All of it: openprogram import --show "${item.id}"`, `… 另有 ${left} 行。查看全部：openprogram import --show "${item.id}"`)] : []),
    ...(more ? [tr(`${more} more files.`, `另有 ${more} 个文件。`)] : []),
  ].join('\n');
}

export function ImportPanel({ say, close }: PanelProps) {
  const { data, error, loading, reload } = useLoaded((signal) => workerJson<ImportScan>('/api/app-import', { signal, timeoutMs: 60_000 }));
  const [chosen, setChosen] = useState<ImportItem[] | null>(null);
  const [picked, setPicked] = useState<ReadonlySet<string>>();
  const [working, setWorking] = useState(false);
  const title = tr('Import from other apps', '从其他应用导入');

  if (!data) {
    return error && !loading
      ? <PanelNote title={title} tone="error" lines={[tr(`Not read: ${error}`, `未能读取：${error}`)]} onClose={close} onRetry={reload} />
      : <PanelNote title={title} lines={[tr('Looking for Claude Code, Claude Desktop, Codex, Cursor, Antigravity and Hermes…', '正在查找 Claude Code、Claude Desktop、Codex、Cursor、Antigravity 和 Hermes…')]} onClose={close} />;
  }
  if (working) return <PanelNote title={title} lines={[tr('Importing. It goes on when you close this.', '正在导入。关闭此面板后仍会继续。')]} onClose={close} />;

  const bring = (items: ImportItem[], withSecrets: boolean) => {
    setWorking(true);
    workerJson<ImportOutcome>('/api/app-import', {
      method: 'POST', timeoutMs: LONG_MS,
      body: { items: items.map((item) => item.id), with_secrets: withSecrets ? items.filter(offersSecrets).map((item) => item.id) : [] },
    }).then((outcome) => say(outcomeText(outcome, items, withSecrets)))
      .catch((failure) => say(tr(`Nothing was imported: ${errorText(failure)}`, `未导入任何内容：${errorText(failure)}`)))
      .finally(close);
  };
  if (chosen) {
    const names = [...new Set(chosen.filter(offersSecrets).flatMap((item) => item.secrets))];
    return (
      <Picker
        title={tr(`They use secrets: ${names.join(', ')}`, `它们使用机密：${names.join(', ')}`)}
        items={[
          { label: tr('Leave the secrets out', '不导入机密'), description: tr('servers that need one stay off until you enter it', '需要机密的服务器在你填写之前保持停用'), value: false },
          { label: tr('Copy the secrets too', '同时复制机密'), description: tr('into this computer’s OpenProgram settings', '复制到本机的 OpenProgram 设置'), value: true },
        ]}
        onSelect={({ value }) => bring(chosen, value)}
        onCancel={() => setChosen(null)}
      />
    );
  }
  const options = importOptions(data.items, picked);
  const unreadable = [
    ...data.unreadable.map((file) => tr(`Could not read ${plainText(file.path || file.app_label)}`, `无法读取 ${plainText(file.path || file.app_label)}`)),
    ...(data.left_out ?? []).map(({ app_label, count, reason }) => tr(`Not listed, ${app_label}: ${count} ${LEFT_OUT[reason] ?? reason}`, `${app_label} 中未列出：${count} 个${LEFT_OUT[reason] ?? reason}`)),
  ];
  if (!options.length) {
    return (
      <PanelNote
        title={title}
        lines={[data.items.length ? tr('Everything found is here already.', '找到的内容都已在这里。') : tr('None of these apps has anything to bring over.', '这些应用中没有可导入的内容。'),
          ...unreadable, tr('Conversations: openprogram sessions import', '会话：openprogram sessions import')]}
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
          .then((preview) => say(previewText(item, preview)), (failure) => say(tr(`Not shown: ${errorText(failure)}`, `未显示：${errorText(failure)}`)));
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
