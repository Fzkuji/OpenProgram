/**
 * /trust: the files the conversation's folder brings that instruct the agent
 * or run something (openprogram/state/store/project/folder_trust.py). They
 * are left out until the person has seen them here and agreed.
 */
import React, { useEffect, useRef, useState } from 'react';
import { Picker, type PickerItem } from '../../../components/Picker.js';
import { errorText, onWorkerChange, plainText, useLoaded, workerJson } from '../../../utils/workerApi.js';
import type { BackendClient } from '../../../ws/client.js';
import { folderTarget, targetQuery, type FolderTarget } from './CommandsPanel.js';
import { PanelNote, type PanelProps } from './panel.js';
import { tr } from '../../../i18n.js';

interface PendingFile { path: string; kind: string; sha256: string; size: number; text: string; cut: boolean; changed: boolean; marked?: boolean; named_by?: string[] }
export interface FolderReview {
  folder: string; state: 'ask' | 'all' | 'off'; by: string; pending: PendingFile[]; agreed: string[];
  /** Left out by the person when they agreed to others. */
  declined?: string[];
  /** The machine the folder is on; "" for this computer. */
  computer?: string;
  /** The outside agent whose files were looked for too. */
  engine?: string;
  /** The folder is too large to be looked through completely. */
  partial?: boolean;
  /** False: the outside agent does not start while these files wait. */
  starts?: boolean;
}
type Choice = 'files' | 'always' | 'off' | 'reset' | { show: PendingFile };
type FileChoice = 'show' | 'switch' | 'back';

const URL_PATH = '/api/folder-trust';
const SHOWN_LINES = 60;
const KINDS: Record<string, string> = {
  get instructions() { return tr('instructions to the agent', '给 Agent 的指令'); }, get command() { return tr('slash command', '斜杠命令'); }, get agent() { return tr('agent', 'Agent'); }, get plugins() { return tr('plugins to load', '要加载的插件'); },
  get settings() { return tr('settings; can hold hooks', '设置，可能包含 hook'); }, get servers() { return tr('MCP servers to start', '要启动的 MCP 服务器'); }, get skill() { return tr('skill', '技能'); },
  get script() { return tr('script that is run', '会运行的脚本'); },
  get setup() { return tr('command that prepares a new worktree', '准备新 worktree 的命令'); },
};

const read = (target: FolderTarget, signal?: AbortSignal) => workerJson<FolderReview>(`${URL_PATH}?${targetQuery(target)}`, { signal });

export function standText(review: FolderReview): string {
  if (review.by === 'setting') {
    const all = tr('New folders are not reviewed (setting tools.review_new_folders); the files of every folder are used', '不审查新文件夹（设置 tools.review_new_folders）；会使用每个文件夹中的文件');
    if (review.pending.length) return all + tr(", except this project's hooks, which wait for your review.", '；这个项目的 hook 除外，它们等待你审查。');
    if (review.declined?.length) return all + tr(", except this project's hooks, as you chose.", '；按你的选择，不使用这个项目的 hook。');
    return all + (review.agreed.length ? tr(", this project's hooks as you agreed.", '；按你的同意使用这个项目的 hook。') : tr('.', '。'));
  }
  if (review.state === 'all') return review.by === 'update' ? tr('This folder was in use before files were reviewed; its files are used. Skills, commands, agents and OpenProgram hooks are used once you trust them.', '此文件夹在引入文件审查之前已在使用；会使用其中的文件。技能、命令、Agent 和 OpenProgram 的 hook 在你信任之后才使用。') : tr('Every file of this folder is used, later ones too.', '会使用此文件夹中的每个文件，包括以后新增的。');
  if (review.state === 'off') return tr('None of the files this folder brings is used.', '不使用此文件夹带来的任何文件。');
  const names = (paths: string[]) => paths.map((path) => plainText(path, 80)).join(', ');
  const left = review.declined ?? [];
  if (review.agreed.length || left.length) {
    return [review.agreed.length ? tr(`Used as you agreed: ${names(review.agreed)}`, `经你同意使用：${names(review.agreed)}`) : '',
      left.length ? tr(`Left out as you chose: ${names(left)}`, `按你的选择不使用：${names(left)}`) : ''].filter(Boolean).join('\n');
  }
  if (review.computer && !review.engine) return tr(`The files on ${plainText(review.computer, 60)} are looked at when an outside agent works there.`, `外部 Agent 在 ${plainText(review.computer, 60)} 上工作时才会查看其中的文件。`);
  return tr('This folder brings no file that instructs the agent or runs programs.', '此文件夹中没有指示 Agent 或运行程序的文件。');
}

const fileKey = (file: PendingFile): string => file.path + file.sha256;

/** `left`: the files taken off the list, by `fileKey`. */
export function reviewItems(review: FolderReview, left: ReadonlySet<string> = new Set()): PickerItem<Choice>[] {
  const waiting = review.state === 'ask' ? review.pending : [];
  const taken = waiting.filter((file) => !left.has(fileKey(file)));
  const settled = review.agreed.length + (review.declined?.length ?? 0) > 0;
  const answers: PickerItem<Choice>[] = [
    ...(taken.length ? [{ label: taken.length < waiting.length ? tr(`Use ${taken.length} of ${waiting.length} files`, `使用 ${waiting.length} 个文件中的 ${taken.length} 个`) : waiting.length === 1 ? tr('Use this file', '使用此文件') : tr(`Use these ${waiting.length} files`, `使用这 ${waiting.length} 个文件`), description: tr('a file that changes asks again', '文件更改后会再次询问'), value: 'files' as const, section: tr('Your answer', '你的选择') }] : []),
    ...(review.state !== 'all' ? [{ label: tr('Always trust this folder', '始终信任此文件夹'), description: tr('every file, later ones too', '所有文件，包括以后新增的'), value: 'always' as const, section: tr('Your answer', '你的选择') }] : []),
    ...(review.state !== 'off' ? [{ label: tr('Never use them', '始终不使用'), description: tr('and do not ask', '并且不再询问'), value: 'off' as const, section: tr('Your answer', '你的选择') }] : []),
    ...(!waiting.length && (review.state !== 'ask' || settled) ? [{ label: tr('Review again', '重新审查'), description: tr('forget the answer', '清除之前的选择'), value: 'reset' as const, section: tr('Your answer', '你的选择') }] : []),
  ];
  const about = (file: PendingFile) => `${KINDS[file.kind] ?? file.kind}${file.named_by?.length ? tr(` · named by ${plainText(file.named_by.join(', '), 80)}`, ` · 由 ${plainText(file.named_by.join('、'), 80)} 引用`) : ''}${file.changed ? tr(' · changed since you agreed', ' · 在你同意后有更改') : ''}`;
  // The files stand first: an answer is chosen after they were seen.
  return [...waiting.map((file): PickerItem<Choice> => ({
    label: plainText(file.path, 160), mark: left.has(fileKey(file)) ? { glyph: '○', tone: 'muted' } : { glyph: '●', tone: 'success' }, description: tr(`${about(file)} · enter shows it or leaves it out`, `${about(file)} · enter 可显示内容或将其排除`),
    value: { show: file }, section: tr('Files that are not used until you agree', '在你同意之前不使用的文件'),
  })), ...answers];
}

/** Put the beginning of a file into the transcript. */
function show(file: PendingFile, say: (text: string) => void): void {
  const lines = file.text.replace(/\r\n/g, '\n').split('\n').map((line) => plainText(line, 400));
  const more = lines.length > SHOWN_LINES || file.cut;
  say(`${plainText(file.path, 200)}:\n${lines.slice(0, SHOWN_LINES).join('\n')}${more ? tr(`\n… the file goes on (${file.size} bytes)`, `\n… 文件尚未显示完（共 ${file.size} 字节）`) : ''}${
    file.marked ? tr('\n[U+…] stands for characters that you would not see and the agent reads.', '\n[U+…] 表示你看不到、但 Agent 会读取的字符。') : ''}`);
}

export function TrustPanel({ client, sessionId, say, close }: PanelProps) {
  const target = folderTarget(sessionId);
  const { data, error, loading, reload } = useLoaded((signal) => read(target, signal));
  const [busy, setBusy] = useState(false);
  const [left, setLeft] = useState<ReadonlySet<string>>(new Set());
  const [chosen, setChosen] = useState<PendingFile | null>(null);
  useEffect(() => onWorkerChange(client, 'folder_trust', reload), [client, reload]);
  if (!data) {
    return error && !loading
      ? <PanelNote title={tr("Files of this folder", '此文件夹的文件')} tone="error" lines={[tr(`Not read: ${error}`, `未能读取：${error}`)]} onClose={close} onRetry={reload} />
      : <PanelNote title={tr("Files of this folder", '此文件夹的文件')} lines={[tr('Reading…', '正在读取…')]} onClose={close} />;
  }
  const items = data.folder && (data.by !== 'setting' || data.state !== 'all') ? reviewItems(data, left) : [];
  if (!items.length || (data.state === 'ask' && !data.pending.length && !data.agreed.length && !data.declined?.length)) {
    return <PanelNote title={tr("Files of this folder", '此文件夹的文件')} lines={[data.folder ? standText(data) : tr('This project is on another machine.', '此项目位于另一台电脑上。')]} onClose={close} />;
  }
  const choose = (value: Choice) => {
    if (busy) return;
    if (typeof value === 'object') { setChosen(value.show); return; }
    const taken = data.pending.filter((file) => !left.has(fileKey(file)));
    const others = data.pending.filter((file) => left.has(fileKey(file)));
    const shas = (files: PendingFile[]) => Object.fromEntries(files.map((file) => [file.path, file.sha256]));
    setBusy(true);
    workerJson<FolderReview>(URL_PATH, { method: 'POST', body: {
      ...target, answer: value,
      ...(value === 'files' ? { files: shas(taken), ...(others.length ? { declined: shas(others) } : {}) } : {}),
    } }).then((now) => { say(value === 'reset' ? tr('The files of this folder are asked about again. /trust shows them.', '此文件夹的文件会重新询问。/trust 可查看。') : standText(now)); close(); },
      (failure) => { setBusy(false); say(tr(`Not saved: ${errorText(failure)}`, `未保存：${errorText(failure)}`)); });
  };
  if (chosen) {
    const off = left.has(fileKey(chosen));
    const act = (what: FileChoice) => {
      if (what === 'show') show(chosen, say);
      if (what === 'switch') {
        const next = new Set(left);
        if (off) next.delete(fileKey(chosen)); else next.add(fileKey(chosen));
        setLeft(next);
      }
      setChosen(null);
    };
    const choices: PickerItem<FileChoice>[] = [
      { label: tr('Show its text', '显示内容'), value: 'show' },
      { label: off ? tr('Use this file', '使用此文件') : tr('Leave this file out', '不使用此文件'), description: tr('counts once you answer for the others', '在你对其他文件作出选择时生效'), value: 'switch' },
      { label: tr('Back', '返回'), value: 'back' },
    ];
    return <Picker key={fileKey(chosen)} title={plainText(chosen.path, 160)} items={choices} labelShare={0.4}
      onSelect={({ value }) => act(value)} onCancel={() => setChosen(null)} />;
  }
  const place = data.computer ? tr(`Files of this folder on ${plainText(data.computer, 60)}`, `此文件夹（位于 ${plainText(data.computer, 60)}）的文件`) : tr('Files of this folder', '此文件夹的文件');
  const title = `${data.pending.length ? place : plainText(standText(data), 160)}${data.partial ? tr(' · too large to look through completely, others may be there', ' · 文件夹过大，未能完整查看，可能还有其他文件') : ''}`;
  return <Picker key="files" title={title} items={items} labelShare={0.4}
    onSelect={({ value }) => choose(value)} onCancel={close} />;
}

/** Say once, for each folder and set of files, that some of them wait for the person's agreement. */
export function useFolderNotice(client: BackendClient, sessionId: string | undefined, say: (text: string) => void): void {
  const said = useRef(new Set<string>());
  const tell = useRef(say);
  tell.current = say;
  useEffect(() => {
    let left = false;
    const look = () => {
      if (client.getState() !== 'connected') return;
      read(folderTarget(sessionId)).then((review) => {
        if (left || review.state !== 'ask' || !review.pending.length) return;
        const about = [review.folder, ...review.pending.map((file) => file.path + file.sha256)].join('\n');
        if (said.current.has(about)) return;
        said.current.add(about);
        const names = review.pending.slice(0, 3).map((file) => plainText(file.path, 80)).join(', ');
        const count = review.pending.length;
        tell.current(tr(`This folder brings ${count === 1 ? tr('a file', '1 个文件') : tr(`${count} files`, `${count} 个文件`)} that instruct${count === 1 ? 's' : ''} the agent or run${count === 1 ? 's' : ''} programs: ${names}${count > 3 ? ', …' : ''}. `, `此文件夹包含 ${count === 1 ? tr('a file', '1 个文件') : tr(`${count} files`, `${count} 个文件`)}，会指示 Agent 或运行程序：${names}${count > 3 ? ', …' : ''}。`)
          + tr(`${count === 1 ? 'It is' : 'They are'} not used until you agree. /trust shows ${count === 1 ? 'it' : 'them'}.`, `在你同意之前不会使用。/trust 可查看。`)
          + (review.starts === false ? tr(' The outside agent of this chat does not start before that.', ' 在此之前，此对话的外部 Agent 不会启动。') : ''));
      }, () => { /* without an answer nothing is known, and nothing of the folder is used */ });
    };
    look();
    const offs = [onWorkerChange(client, 'folder_trust', look), client.onState((state) => { if (state === 'connected') look(); })];
    return () => { left = true; offs.forEach((off) => off()); };
  }, [client, sessionId]);
}
