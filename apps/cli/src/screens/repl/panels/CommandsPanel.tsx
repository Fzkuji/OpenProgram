/**
 * /run: the commands of the conversation's folder (openprogram/host/project_commands.py):
 * start, test and build as the project's files offer them, the person's own,
 * and what prepares a new worktree. One that never ran starts at once; for
 * the others a second list has its output, stop, run again and the question
 * to the agent. The end of a run is said in the transcript, also when the
 * panel was closed.
 */
import React, { useEffect, useState } from 'react';
import stripAnsi from 'strip-ansi';
import { Picker, type PickerItem, type PickerMark } from '../../../components/Picker.js';
import { errorText, onWorkerChange, plainText, useLoaded, workerJson } from '../../../utils/workerApi.js';
import type { BackendClient } from '../../../ws/client.js';
import { PanelNote, type PanelProps } from './panel.js';
import { tr } from '../../../i18n.js';

export interface CommandRun {
  id: string; session_id: string; name: string; command: string; last_line: string; page?: string;
  status: 'running' | 'passed' | 'failed' | 'stopped' | 'unknown';
  exit_code: number | null;
}
interface ProjectCommand { name: string; command: string; folder: string; source: string; own: boolean; run: CommandRun | null }
interface Preparation { command: string; source: string; for_new: boolean; due: boolean; run: CommandRun | null }
export interface ProjectCommands { folder: string; worktree: boolean; commands: ProjectCommand[]; prepare: Preparation | null; run?: CommandRun | null }
/** The conversation's folder, or the one the terminal was started in while there is no conversation. */
export type FolderTarget = { session_id: string } | { path: string };

const PREPARE = '@prepare';
const OUTPUT_LINES = 40;
const URL_PATH = '/api/project-commands';

export const folderTarget = (sessionId?: string): FolderTarget => (sessionId ? { session_id: sessionId } : { path: process.cwd() });
export const targetQuery = (target: FolderTarget): string => new URLSearchParams({ ...target }).toString();

const read = (target: FolderTarget, signal?: AbortSignal) => workerJson<ProjectCommands>(`${URL_PATH}?${targetQuery(target)}`, { signal });
const change = <T = ProjectCommands,>(target: FolderTarget, body: object) =>
  workerJson<T>(URL_PATH, { method: 'POST', body: { ...target, ...body } });

const nameOf = (name: string): string => (name === PREPARE ? tr('Prepare', '准备') : plainText(name, 80));
const runOf = (shown: ProjectCommands, name: string): CommandRun | null =>
  (name === PREPARE ? shown.prepare?.run : shown.commands.find((item) => item.name === name)?.run) ?? null;

export function runText(run: CommandRun): string {
  switch (run.status) {
    case 'running': return tr('running', '运行中');
    case 'passed': return tr('passed', '已通过');
    case 'failed': return tr(`failed (exit code ${run.exit_code ?? '?'})`, `失败（退出码 ${run.exit_code ?? '?'}）`);
    case 'stopped': return tr('stopped', '已停止');
    default: return tr('its end was not seen', '未能获知其结束情况');
  }
}
const MARKS: Record<CommandRun['status'], PickerMark> = {
  running: { glyph: '●', tone: 'success' }, passed: { glyph: '✓', tone: 'success' }, failed: { glyph: '✗', tone: 'error' },
  stopped: { glyph: '○', tone: 'muted' }, unknown: { glyph: '?', tone: 'warning' },
};

/** Say how a run ended, once it has. */
function tellEnd(client: BackendClient, target: FolderTarget, started: CommandRun, say: (text: string) => void): void {
  const name = nameOf(started.name);
  let off = () => {};
  let done = false;
  const look = () => {
    read(target).then((shown) => {
      const run = runOf(shown, started.name);
      if (done || (run?.id === started.id && run.status === 'running')) return;
      done = true;
      off();
      if (run?.id !== started.id || run.status === 'stopped') return;
      const last = plainText(run.last_line, 200);
      say(`${name} ${runText(run)}.${run.status === 'failed'
        ? tr(`${last ? ` ${last}` : ''}\n${started.name === PREPARE ? tr('The folder can be used all the same; packages may be missing. ', '文件夹仍可使用，但可能缺少依赖包。') : ''}/run shows its output and asks the agent about it.`, `${last ? ` ${last}` : ''}\n${started.name === PREPARE ? tr('The folder can be used all the same; packages may be missing. ', '文件夹仍可使用，但可能缺少依赖包。') : ''}/run 可显示其输出，并向 Agent 询问。`) : ''}`);
    }, () => { /* the next change reads again */ });
  };
  off = onWorkerChange(client, 'processes', look);
  // It may have ended before this was listening.
  look();
}

/** Run a command by its name; what became of it is said in the transcript. */
export async function runNamed(client: BackendClient, target: FolderTarget, name: string, say: (text: string) => void): Promise<void> {
  try {
    let wanted = name;
    if (name !== PREPARE) {
      const { commands, folder, prepare } = await read(target);
      if (!folder) {
        say(tr('The commands of a project run on this computer, and this project is on another machine.', '项目的命令在本机运行，而此项目位于另一台电脑上。'));
        return;
      }
      const found = commands.find((item) => item.name.toLowerCase() === name.toLowerCase());
      if (!found && prepare?.command && ['prepare', '准备'].includes(name.toLowerCase())) return await runNamed(client, target, PREPARE, say);
      if (!found) {
        say(commands.length ? tr(`This project has no command called ${name}. It has: ${commands.map((item) => plainText(item.name, 60)).join(', ')}`, `此项目没有名为 ${name} 的命令。现有：${commands.map((item) => plainText(item.name, 60)).join(', ')}`)
          : tr(`No commands were found in ${plainText(folder, 200)}.`, `在 ${plainText(folder, 200)} 中没有找到命令。`));
        return;
      }
      wanted = found.name;
    }
    const { run } = await change<{ run: CommandRun }>(target, { action: 'run', name: wanted });
    say(tr(`${nameOf(wanted)} runs: ${plainText(run.command)}  (/run shows its output or stops it)`, `${nameOf(wanted)} 正在运行：${plainText(run.command)}  （/run 可显示输出或停止）`));
    tellEnd(client, target, run, say);
  } catch (failure) {
    say(tr(`${nameOf(name)} did not start: ${errorText(failure)}`, `${nameOf(name)} 未启动：${errorText(failure)}`));
  }
}

export function commandItems(shown: ProjectCommands): PickerItem<string>[] {
  const row = (name: string, label: string, command: string, run: CommandRun | null, section: string): PickerItem<string> => ({
    label, value: name, section, mark: run ? MARKS[run.status] : { glyph: ' ', tone: 'muted' },
    description: plainText(run && run.status !== 'passed' ? [runText(run), run.last_line].filter(Boolean).join(' · ') : command, 200),
  });
  const { prepare } = shown;
  const preparation = prepare?.command
    ? [row(PREPARE, prepare.run && !prepare.due ? tr('Prepare again', '重新准备') : tr('Prepare', '准备'), prepare.command, prepare.run,
      shown.worktree ? tr('Prepare this worktree', '准备此 worktree') : tr('Prepare this folder', '准备此文件夹'))] : [];
  const commands = shown.commands.map((item) => row(item.name, plainText(item.name, 60), item.command, item.run, tr('Commands', '命令')));
  return prepare?.due ? [...preparation, ...commands] : [...commands, ...preparation];
}

type Act = 'run' | 'output' | 'stop' | 'ask' | 'every' | 'back';

export function CommandsPanel({ client, sessionId, say, close, write }: PanelProps & { write: (text: string) => void }) {
  const target = folderTarget(sessionId);
  const { data, error, loading, reload } = useLoaded((signal) => read(target, signal));
  const [chosen, setChosen] = useState<string | null>(null);
  useEffect(() => {
    const offs = ['processes', 'project_commands'].map((topic) => onWorkerChange(client, topic, reload));
    return () => offs.forEach((off) => off());
  }, [client, reload]);

  if (!data) {
    return error && !loading
      ? <PanelNote title={tr("Commands", '命令')} tone="error" lines={[tr(`Not read: ${error}`, `未能读取：${error}`)]} onClose={close} onRetry={reload} />
      : <PanelNote title={tr("Commands", '命令')} lines={[tr("Reading the project's commands…", '正在读取项目的命令…')]} onClose={close} />;
  }
  if (!data.folder) return <PanelNote title={tr("Commands", '命令')} lines={[tr('The commands of a project run on this computer, and this project is on another machine.', '项目的命令在本机运行，而此项目位于另一台电脑上。')]} onClose={close} />;
  const items = commandItems(data);
  if (!items.length) {
    return <PanelNote title={tr("Commands", '命令')} lines={[tr("The project's files offer no command to start, test or build it.", '项目文件中没有用于启动、测试或构建的命令。'),
      tr('Add one: openprogram projects commands --add NAME COMMAND', '添加命令：openprogram projects commands --add NAME COMMAND')]} onClose={close} />;
  }
  if (chosen) {
    const run = runOf(data, chosen);
    const prepare = chosen === PREPARE ? data.prepare : null;
    const act = (what: Act) => {
      const refused = (failure: unknown) => say(tr(`Not done: ${errorText(failure)}`, `未完成：${errorText(failure)}`));
      if (what === 'back') { setChosen(null); return; }
      if (what === 'run') { void runNamed(client, target, chosen, say); close(); return; }
      if (what === 'stop') change(target, { action: 'stop', name: chosen }).then(() => { say(tr(`${nameOf(chosen)} stopped.`, `${nameOf(chosen)} 已停止。`)); reload(); }, refused);
      if (what === 'every' && prepare) {
        change(target, { action: 'settings', ...(prepare.for_new ? { prepare_new: false } : { prepare: prepare.command, prepare_new: true }) })
          .then(() => {
            say(prepare.for_new ? tr('New worktrees are not prepared by themselves any more.', '新的 worktree 不再自动准备。') : tr(`Every new worktree of this project runs: ${plainText(prepare.command)}`, `此项目的每个新 worktree 都会运行：${plainText(prepare.command)}`));
            reload();
          }, refused);
      }
      if (what === 'output' && run) {
        workerJson<{ output?: unknown }>(`/api/process/${encodeURIComponent(run.id)}?session_id=${encodeURIComponent(run.session_id)}`).then(({ output }) => {
          const lines = stripAnsi(typeof output === 'string' ? output : '').replace(/\r\n?/g, '\n').trimEnd().split('\n');
          const shown = lines.slice(-OUTPUT_LINES).join('\n');
          say(shown.trim() ? tr(`Output of ${nameOf(chosen)}:\n${lines.length > OUTPUT_LINES ? tr(`… ${lines.length - OUTPUT_LINES} earlier lines\n`, `… 前面还有 ${lines.length - OUTPUT_LINES} 行\n`) : ''}${shown}`, `${nameOf(chosen)} 的输出：\n${lines.length > OUTPUT_LINES ? tr(`… ${lines.length - OUTPUT_LINES} earlier lines\n`, `… 前面还有 ${lines.length - OUTPUT_LINES} 行\n`) : ''}${shown}`)
            : tr(`${nameOf(chosen)} has written nothing yet.`, `${nameOf(chosen)} 还没有输出。`));
        }, refused);
      }
      if (what === 'ask') change<{ question: string }>(target, { action: 'question', name: chosen }).then(({ question }) => write(question), refused);
      close();
    };
    const going = run?.status === 'running';
    const choices: PickerItem<Act>[] = [
      ...(run?.status === 'failed' ? [{ label: tr('Ask the agent about this failure', '就此失败询问 Agent'), description: tr('puts it into the input with the end of the output', '连同输出末尾放入输入框'), value: 'ask' as const }] : []),
      ...(going ? [{ label: tr('Stop it', '停止它'), value: 'stop' as const }] : [{ label: run ? tr('Run again', '再次运行') : tr('Run', '运行'), description: plainText(prepare?.command ?? run?.command, 160), value: 'run' as const }]),
      ...(run ? [{ label: tr('Show its output', '显示输出'), description: tr(`the last ${OUTPUT_LINES} lines`, `最后 ${OUTPUT_LINES} 行`), value: 'output' as const }] : []),
      ...(prepare ? [{ label: prepare.for_new ? tr('Do not run it in new worktrees', '不在新的 worktree 中运行') : tr('Run it in every new worktree', '在每个新的 worktree 中运行'), description: tr('this command as it is now', '按此命令目前的内容'), value: 'every' as const }] : []),
      { label: tr('Back', '返回'), value: 'back' },
    ];
    return <Picker key={chosen} title={`${nameOf(chosen)}${run ? ` · ${runText(run)}` : ''}`} items={choices} labelShare={0.4}
      onSelect={({ value }) => act(value)} onCancel={() => setChosen(null)} />;
  }
  return (
    <Picker key="list" title={tr("Commands of this project", '此项目的命令')} items={items} labelShare={0.4} onCancel={close}
      onSelect={({ value }) => {
        if (value !== PREPARE && !runOf(data, value)) { void runNamed(client, target, value, say); close(); } else setChosen(value);
      }} />
  );
}
