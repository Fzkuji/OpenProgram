/**
 * /computers: the same setup on the paired computers, and /continue-on: this
 * conversation continued on one of them
 * (openprogram/interfaces/server/routes/identity/own_computers.py). What
 * differs, or what goes along and what stays, is shown before anything is
 * done. The work goes on in the Worker when the panel is closed.
 */
import React, { useEffect, useRef, useState } from 'react';
import { Picker, type PickerItem } from '../../../components/Picker.js';
import { Confirm } from '../../../ui/Confirm.js';
import { errorText, onWorkerChange, plainText, useLoaded, workerJson } from '../../../utils/workerApi.js';
import { PanelNote, type PanelProps } from './panel.js';
import { dateText } from '../../../../../web/lib/i18n/format.ts';
import { tr } from '../../../i18n.js';

const ROUTE = '/api/own-computers';
/** Comparing and moving wait for the other computer. */
const LONG_MS = 5 * 60_000;

interface Last { at: number; worked_at?: number; error?: string; message?: string; message_zh?: string; sent?: number; fetched?: number; refused?: unknown[] }
interface Computer { id: string; name: string; enabled: boolean; on: boolean; kinds: string[]; waiting: number; last: Last | null }
interface Run { id: string; name: string; at: number; undone: boolean; sent: number; fetched: number; from_there: boolean }
interface Move {
  id: string; session_id: string; machine_id?: string; name: string; title: string; way: string; state: string; stage: string; done: number; total: number;
  message?: string | null; message_zh?: string | null; new_session_id?: string; archived?: boolean; files_changed?: boolean; used_again?: boolean;
  project?: { folder?: string; ignored?: { kept?: string[] } } | null;
}
interface State { computers: Computer[]; not_asked?: { id: string; name: string }[]; runs: Run[]; moves: Move[] }
interface Row {
  id: string; kind: string; label: string; label_zh?: string; action: 'send' | 'fetch' | 'choose' | 'stay'; here: string; there: string;
  on_here: boolean; on_there: boolean; secrets: string[]; reason?: string; reason_text?: string; reason_text_zh?: string;
}
interface Comparison { rows: Row[]; same: number; notices: string[] }
interface ProjectChoice { how: 'forward' | 'worktree' | 'new' | 'none'; path?: string; name?: string }
interface Plan {
  title: string; refused: { message: string; message_zh?: string } | null; choices: ProjectChoice[]; notes: { code: string; text: string; text_zh: string }[];
  ignored_files?: { path: string; size: number }[];
}

const post = <T,>(path: string, body: unknown = {}) => workerJson<T>(`${ROUTE}${path}`, { method: 'POST', body, timeoutMs: LONG_MS });
const kindText = (kind: string): string => ({
  settings: tr('Settings', '设置'), skills: tr('Skills', '技能'), commands: tr('Commands', '命令'), mcp: tr('MCP servers', 'MCP 服务器'),
  instructions: tr('Instructions', '指令'), models: tr('Model services', '模型服务'), keys: tr('Keys', '密钥'),
}[kind] ?? kind);
/** A sentence of the Worker, in Chinese where it has one. */
const said = (from: { message?: string | null; message_zh?: string | null } | null | undefined): string => tr(plainText(from?.message), plainText(from?.message_zh) || plainText(from?.message));

function noticeText(notice: string, name: string): string {
  const [what, kind = ''] = notice.split(':');
  if (what === 'keys_off') return tr(`keys not allowed on ${name}`, `${name} 未允许复制密钥`);
  if (what === 'not_mine_there') return tr(`this computer is not among your devices on ${name}, so no keys`, `在 ${name} 上，这台电脑不在你的设备中，因此不含密钥`);
  if (what === 'unreadable_here') return tr(`${kindText(kind)}: damaged file here, left alone`, `${kindText(kind)}：这台电脑上的文件已损坏，不改动`);
  if (what === 'unreadable_there') return tr(`${kindText(kind)}: damaged file on ${name}, left alone`, `${kindText(kind)}：${name} 上的文件已损坏，不改动`);
  return tr('no encryption, so no keys', '未加密，因此不含密钥');
}
const KINDS = ['settings', 'skills', 'commands', 'mcp', 'instructions', 'models', 'keys'];

export function moveText(move: Move): string {
  const stage: Record<string, string> = {
    packing: tr('collecting', '正在整理'), sending: tr('transferring', '正在传输'), arriving: tr('putting in place', '正在写入'), leaving: tr('finishing', '正在完成'),
  };
  if (move.state === 'running') {
    return `${stage[move.stage] ?? move.stage}${move.stage === 'sending' && move.total ? ` ${Math.floor(100 * move.done / move.total)}%` : ''}`;
  }
  if (move.state === 'done' && move.archived === false) {
    return move.files_changed
      ? tr("done; the project's files changed meanwhile and did not go along, so it is on both computers now", '已完成；期间项目文件又有改动且未随之移动，因此两台电脑上各有一份')
      : tr('done; it went on where it was meanwhile, so it is on both computers now', '已完成；期间原对话又有新消息，因此两台电脑上各有一份');
  }
  return {
    done: tr('done', '已完成'), cancelled: tr('cancelled', '已取消'),
    interrupted: tr('interrupted; it can go on', '已中断，可以继续'), failed: said(move) || tr('failed', '失败'),
  }[move.state] ?? move.state;
}

export function rowText(row: Row, name: string): string {
  const without = row.secrets.length ? tr(` (without ${row.secrets.join(', ')})`, `（不含 ${row.secrets.join('、')}）`) : '';
  if (row.action === 'stay') return tr(`stays: ${row.reason_text || row.reason}`, `不同步：${row.reason_text_zh || row.reason}`);
  if (row.action === 'choose') return tr('different on both: choose', '两台不同：请选择');
  if (row.action === 'send') return (row.on_here ? tr(`goes to ${name}`, `发送到 ${name}`) : tr(`removed on ${name}`, `从 ${name} 移除`)) + without;
  return (row.on_there ? tr('comes here', '接收到这台电脑') : tr('removed here', '从这台电脑移除')) + without;
}

const Loading = ({ title, onClose }: { title: string; onClose: () => void }) => (
  <PanelNote title={title} lines={[tr('Loading…', '正在加载…')]} onClose={onClose} />
);

export function ComputersPanel({ client, sessionId, say, close, moving = false }: PanelProps & { moving?: boolean }) {
  const { data, error, loading, reload } = useLoaded((signal) => workerJson<State>(ROUTE, { signal }));
  const [chosen, setChosen] = useState<{ id: string; what: 'menu' | 'compare' | 'move' } | null>(null);
  const [undoing, setUndoing] = useState<Run | null>(null);
  const [returning, setReturning] = useState<Move | null>(null);
  useEffect(() => onWorkerChange(client, 'own.computers', reload), [client, reload]);
  const title = moving ? tr('Continue on another computer', '在另一台电脑上继续') : tr('Your computers', '你的电脑');
  if (!data) {
    return error && !loading ? <PanelNote title={title} tone="error" lines={[error]} onClose={close} onRetry={reload} /> : <Loading title={title} onClose={close} />;
  }
  const { computers } = data;
  if (!computers.length && data.not_asked?.length) {
    const names = data.not_asked.map((one) => one.name).join(', ');
    return <PanelNote title={title} onClose={close}
      lines={[tr(`Is this yours: ${names}? Answer that in the web page: Settings > Devices. If nothing is asked there, pair again.`,
        `${names} 是你的吗？请在网页中回答：设置 > 设备。如果那里没有提问，请重新配对。`)]} />;
  }
  if (!computers.length) {
    return <PanelNote title={title} onClose={close}
      lines={[tr('No other computer of yours is paired. Pair one in the web page: Settings > Devices > Add device.', '还没有配对你的其他电脑。请在网页中配对：设置 > 设备 > 添加设备。')]} />;
  }
  if (returning) {
    const from = computers.find((one) => one.id === returning.machine_id);
    return from && returning.new_session_id
      ? <MovePlan key="back" computer={from} sessionId={returning.new_session_id} way="here" back={() => setReturning(null)} say={say} close={close} />
      : <PanelNote title={title} lines={[tr(`${returning.name} is not paired any more. Pair it again in the web page: Settings > Devices.`, `${returning.name} 不再配对。请在网页中重新配对：设置 > 设备。`)]} onClose={() => setReturning(null)} />;
  }
  // The conversation is on its way: how far it is, or why it stopped. Used here again, it can go anew.
  const move = sessionId ? data.moves.find((one) => one.session_id === sessionId && one.state !== 'cancelled' && !(one.state === 'done' && (one.archived === undefined || one.used_again))) : undefined;
  if (moving && move && !(chosen && chosen.what === 'move')) return <MoveView move={move} say={say} close={close} reload={reload} again={() => setChosen({ id: '', what: 'move' })} bringBack={() => setReturning(move)} />;
  const computer = computers.find((one) => one.id === chosen?.id) ?? (computers.length === 1 && (moving || chosen) ? computers[0] : undefined);
  const back = () => (moving && computers.length === 1 ? close() : setChosen(null));
  if (computer && sessionId && (moving || chosen?.what === 'move')) {
    return <MovePlan key={computer.id} computer={computer} sessionId={sessionId} back={back} say={say} close={close} />;
  }
  if (computer && chosen?.what === 'compare') return <CompareView key={computer.id} computer={computer} back={back} say={say} close={close} />;
  if (undoing) {
    return (
      <Confirm title={tr('Put back what this change replaced? Those items then stay different on the two computers.', '恢复这次改动所替换的内容？之后这些项目在两台电脑上保持不同。')}
        yesLabel={tr('Undo', '撤销')} noLabel={tr('Cancel', '取消')} defaultYes={false} onCancel={() => setUndoing(null)}
        onConfirm={() => {
          setUndoing(null);
          post<{ undone: number; kept: string[] }>(`/runs/${undoing.id}/undo`)
            .then((done) => say(tr(`${done.undone} put back, ${done.kept.length} kept`, `已恢复 ${done.undone} 项，保留 ${done.kept.length} 项`)))
            .catch((failure) => say(errorText(failure))).finally(reload);
        }} />
    );
  }
  if (computer && chosen?.what === 'menu') {
    const items: PickerItem<'compare' | 'sync' | 'off' | 'move' | 'back'>[] = [
      { label: computer.on ? tr('See what differs', '查看差异') : tr('Use the same setup', '使用相同配置'), description: tr('nothing is changed yet', '尚不会改动任何内容'), value: 'compare' },
      ...(computer.on ? [
        { label: tr('Sync now', '立即同步'), value: 'sync' as const },
        { label: tr('Turn off', '关闭'), description: tr('nothing is removed', '不会移除任何内容'), value: 'off' as const },
      ] : []),
      ...(sessionId ? [{ label: tr('Continue this conversation there', '在那台电脑上继续此对话'), value: 'move' as const }] : []),
      { label: tr('Back', '返回'), value: 'back' },
    ];
    return (
      <Picker key="menu" title={computer.name} items={items} onCancel={back} onSelect={({ value }) => {
        if (value === 'back') { back(); return; }
        if (value === 'compare' || value === 'move') { setChosen({ id: computer.id, what: value }); return; }
        setChosen(null);
        (value === 'off'
          ? workerJson(`${ROUTE}/machines/${encodeURIComponent(computer.id)}`, { method: 'PATCH', body: { on: false } }).then(() => tr(`Off for ${computer.name}. What was shared stays on both.`, `已对 ${computer.name} 关闭。已共享的内容保留在两台电脑上。`))
          : post<Last & { waiting: string[]; removals: number }>(`/machines/${encodeURIComponent(computer.id)}/sync`).then((done) => (done.waiting.length + done.removals
            ? tr(`${done.waiting.length + done.removals} wait for your choice in /computers`, `${done.waiting.length + done.removals} 项等待你在 /computers 中选择`)
            : tr(`Same setup as ${computer.name}`, `配置与 ${computer.name} 相同`)))
        ).then(say).catch((failure) => say(errorText(failure))).finally(reload);
      }} />
    );
  }
  const items: PickerItem<Computer | Run>[] = computers.map((one) => ({
    label: one.name, value: one,
    description: one.waiting ? tr(`${one.waiting} wait for your choice`, `${one.waiting} 项等待选择`)
      : one.on && one.last?.error ? said(one.last) : one.on ? tr('same setup', '配置相同') : tr('not shared', '未共享'),
  }));
  if (!moving) {
    items.push(...data.runs.filter((run) => !run.undone).slice(0, 5).map((run) => ({
      label: dateText(tr, run.at, 'full'), section: tr('Last changes: choose one to undo it', '最近的改动：选择一项以撤销'), value: run,
      description: run.from_there ? tr(`changed here by ${run.name}: ${run.fetched}`, `由 ${run.name} 更新：${run.fetched} 项`)
        : tr(`${run.name}: ${run.sent} sent, ${run.fetched} received`, `${run.name}：发送 ${run.sent} 项，接收 ${run.fetched} 项`),
    })));
  }
  return (
    <Picker key="list" title={title} items={items} onCancel={close} onSelect={({ value }) => {
      if ('undone' in value) setUndoing(value);
      else setChosen({ id: value.id, what: moving ? 'move' : 'menu' });
    }} />
  );
}

function CompareView({ computer, back, say, close }: { computer: Computer; back: () => void; say: (text: string) => void; close: () => void }) {
  const [kinds, setKinds] = useState(computer.kinds);
  const [choices, setChoices] = useState<Record<string, string>>({});
  const [row, setRow] = useState<Row | null>(null);
  const [asking, setAsking] = useState(false);
  const [working, setWorking] = useState(false);
  const { data, error, loading, reload } = useLoaded(() => post<Comparison>(`/machines/${encodeURIComponent(computer.id)}/compare`, { kinds }));
  const title = tr(`Same setup as ${computer.name}`, `与 ${computer.name} 使用相同配置`);
  const asked = kinds.join(' ');
  const compared = useRef(asked);
  useEffect(() => {
    // The first comparison is the one the panel opened with.
    if (compared.current === asked) return;
    compared.current = asked;
    reload();
  }, [asked, reload]);

  if (working) return <PanelNote title={title} lines={[tr('Working. It goes on when you close this.', '正在处理。关闭此面板后仍会继续。')]} onClose={close} />;
  if (asking) {
    return (
      <Picker key="kinds" title={tr('What is shared: choose to switch, esc when done', '共享的内容：选择以切换，esc 完成')} onCancel={() => setAsking(false)}
        items={KINDS.map((kind) => ({ label: kindText(kind), description: kinds.includes(kind) ? tr('shared', '共享') : tr('not shared', '不共享'), value: kind }))}
        onSelect={({ value }) => setKinds((now) => KINDS.filter((kind) => (kind === value ? !now.includes(kind) : now.includes(kind))))} />
    );
  }
  if (!data || loading) return error && !loading ? <PanelNote title={title} tone="error" lines={[error]} onClose={back} onRetry={reload} /> : <Loading title={title} onClose={back} />;
  if (row) {
    const open = row.action === 'choose' || row.reason === 'apart';
    return (
      <Picker key={row.id} title={row.label} onCancel={() => setRow(null)}
        items={[
          ...(open ? [
            { label: row.on_here ? tr("This computer's", '使用这台电脑的') : tr(`Remove it on ${computer.name}`, `从 ${computer.name} 移除`), description: row.here, value: 'here' },
            { label: row.on_there ? tr(`${computer.name}'s`, `使用 ${computer.name} 的`) : tr('Remove it here', '从这台电脑移除'), description: row.there, value: 'there' },
          ] : [{ label: tr('The same on both', '两台相同'), value: '' }]),
          { label: tr('Keep them different', '保持不同'), value: 'apart' },
        ]}
        onSelect={({ value }) => { setChoices((now) => ({ ...now, [row.id]: value })); setRow(null); }} />
    );
  }
  const goes = data.rows.filter((one) => one.action !== 'stay');
  const items: PickerItem<Row | 'go' | 'kinds'>[] = [
    { label: computer.on ? tr('Make them the same', '使两台相同') : tr('Turn it on', '开启'), value: 'go',
      description: tr(`${goes.length} differ, ${data.same} are the same`, `${goes.length} 项不同，${data.same} 项相同`) },
    { label: tr('What is shared…', '共享的内容…'), description: kinds.map(kindText).join(', '), value: 'kinds' },
    ...data.rows.map((one) => ({
      label: tr(one.label, one.label_zh || one.label), section: kindText(one.kind), value: one,
      description: choices[one.id] ? { here: tr("this computer's", '使用这台电脑的'), there: tr(`${computer.name}'s`, `使用 ${computer.name} 的`), apart: tr('kept different', '保持不同') }[choices[one.id]!] : rowText(one, computer.name),
    })),
  ];
  return (
    <Picker key="differences" title={title + data.notices.map((notice) => ` · ${noticeText(notice, computer.name)}`).join('')}
      items={items} labelShare={0.4} onCancel={back} onSelect={({ value }) => {
        if (value === 'kinds') setAsking(true);
        else if (value === 'go') {
          setWorking(true);
          post<{ sent: number; fetched: number; refused: unknown[]; waiting: string[] }>(`/machines/${encodeURIComponent(computer.id)}/sync`,
            { kinds, on: true, choices: Object.fromEntries(Object.entries(choices).filter(([, choice]) => choice)) })
            .then((done) => say(tr(`${computer.name}: ${done.sent} sent, ${done.fetched} received`, `${computer.name}：发送 ${done.sent} 项，接收 ${done.fetched} 项`)
              + (done.waiting.length ? tr(`, ${done.waiting.length} wait for your choice`, `，${done.waiting.length} 项等待选择`) : '')
              + (done.refused.length ? tr(`, ${done.refused.length} not written`, `，${done.refused.length} 项未写入`) : '')))
            .catch((failure) => say(tr(`Not done: ${errorText(failure)}`, `未完成：${errorText(failure)}`))).finally(close);
        } else if (value.action !== 'stay' || value.reason === 'apart') setRow(value);
      }} />
  );
}

export function choiceText(choice: ProjectChoice, name: string): { label: string; description: string } {
  return {
    forward: { label: tr(`Into the project ${choice.name}`, `放入项目 ${choice.name}`), description: tr(`${choice.path}, which has no changes of its own`, `${choice.path}，没有自己的改动`) },
    worktree: { label: tr(`In a worktree beside ${choice.name}`, `放在 ${choice.name} 旁的 worktree 中`), description: tr('the files there stay as they are', '那里的文件保持不变') },
    new: { label: tr('In a new folder', '放入新文件夹'), description: tr(`${choice.path} on ${name}`, `${name} 上的 ${choice.path}`) },
    none: { label: tr('Only the conversation', '仅移动对话'), description: tr("the project's files stay", '项目文件留在原处') },
  }[choice.how];
}

function MovePlan({ computer, sessionId, way = 'there', back, say, close }: {
  computer: Computer; sessionId: string; way?: 'there' | 'here'; back: () => void; say: (text: string) => void; close: () => void;
}) {
  const asked = { session_id: sessionId, machine_id: computer.id, way };
  const { data: plan, error, loading, reload } = useLoaded(() => post<Plan>('/moves/plan', asked));
  const [view, setView] = useState<'plan' | 'stays' | 'ignored'>('plan');
  const [ignored, setIgnored] = useState<string[]>([]);
  const title = way === 'there' ? tr(`Continue on ${computer.name}: the copy here is archived`, `在 ${computer.name} 上继续：这里的副本会归档`)
    : tr(`Continue here: the copy on ${computer.name} is archived`, `在这台电脑上继续：${computer.name} 上的副本会归档`);
  const place = way === 'there' ? computer.name : tr('this computer', '这台电脑');
  if (!plan) return error && !loading ? <PanelNote title={title} tone="error" lines={[error]} onClose={back} onRetry={reload} /> : <Loading title={title} onClose={back} />;
  if (plan.refused) return <PanelNote title={title} lines={[said(plan.refused)]} onClose={back} />;
  if (view === 'ignored') {
    return (
      <Picker key="ignored" title={tr('Files that Git ignores: choose the ones that go along, esc when done', 'Git 忽略的文件：选择要一起移动的，esc 完成')} onCancel={() => setView('plan')}
        items={(plan.ignored_files ?? []).map(({ path }) => ({ label: path, value: path, description: ignored.includes(path) ? tr('goes along', '一起移动') : tr('stays', '不移动') }))}
        onSelect={({ value }) => setIgnored((now) => (now.includes(value) ? now.filter((path) => path !== value) : [...now, value]))} />
    );
  }
  if (view === 'stays') return <PanelNote title={tr('What stays or is different', '不会移动或有所不同的内容')} lines={plan.notes.map((note) => plainText(tr(note.text, note.text_zh)))} onClose={() => setView('plan')} />;
  const items: PickerItem<ProjectChoice | 'stays' | 'ignored'>[] = [
    ...plan.choices.map((choice) => ({ ...choiceText(choice, place), value: choice })),
    ...(plan.ignored_files?.length ? [{ label: tr('Take along files Git ignores…', '同时移动 Git 忽略的文件…'), value: 'ignored' as const,
      description: ignored.length ? ignored.join(', ') : tr(`${plan.ignored_files.length} can go along`, `${plan.ignored_files.length} 个可一起移动`) }] : []),
    ...(plan.notes.length ? [{ label: tr('What stays…', '不会移动的内容…'), description: tr(`${plan.notes.length} notes`, `${plan.notes.length} 条说明`), value: 'stays' as const }] : []),
  ];
  return (
    <Picker key="plan" title={title} items={items} labelShare={0.4} onCancel={back} onSelect={({ value }) => {
      if (value === 'stays' || value === 'ignored') { setView(value); return; }
      post<Move>('/moves', { ...asked, choice: ignored.length && value.how !== 'none' ? { ...value, ignored } : value })
        .then(() => say(way === 'there' ? tr(`Moving to ${computer.name}. /continue-on shows how far it is.`, `正在移动到 ${computer.name}。/continue-on 显示进度。`)
          : tr(`It is coming from ${computer.name}. It is in the list of conversations when it is here.`, `正在从 ${computer.name} 移过来。完成后会出现在对话列表中。`)))
        .catch((failure) => say(tr(`Not moved: ${errorText(failure)}`, `未移动：${errorText(failure)}`))).finally(close);
    }} />
  );
}

function MoveView({ move, say, close, reload, again, bringBack }: {
  move: Move; say: (text: string) => void; close: () => void; reload: () => void; again: () => void; bringBack: () => void;
}) {
  const act = (what: 'again' | 'cancel') => {
    post(`/moves/${move.id}/${what}`).catch((failure) => say(errorText(failure))).finally(reload);
  };
  const items: PickerItem<'close' | 'again' | 'cancel' | 'stay' | 'anew' | 'back'>[] = [
    { label: tr('Close', '关闭'), value: 'close' },
    ...(move.state === 'failed' || move.state === 'interrupted' ? [{ label: tr('Try again', '重试'), value: 'again' as const }] : []),
    ...(move.state === 'done' && !move.archived ? [{ label: tr('Move it once more', '再次移动'), value: 'anew' as const }] : move.state === 'done'
      ? [{ label: tr('Bring it back', '移回这台电脑'), description: tr(`with what was added on ${move.name}`, `包括在 ${move.name} 上新增的内容`), value: 'back' as const },
        { label: tr('Use the copy here after all', '仍使用这里的副本'), description: tr('the one there stays', '那台电脑上的保留'), value: 'stay' as const },
        { label: tr('Move it once more', '再次移动'), value: 'anew' as const }]
      : move.new_session_id ? [] : [{ label: tr('Cancel the move', '取消移动'), value: 'cancel' as const }]),
  ];
  return (
    <Picker key={move.id} title={`${move.name}: ${moveText(move)}${move.project?.folder ? ` · ${move.project.folder}` : ''}`} items={items} onCancel={close} onSelect={({ value }) => {
      if (value === 'close') close();
      else if (value === 'anew') again();
      else if (value === 'back') bringBack();
      else if (value === 'stay') {
        post('/stay', { session_id: move.session_id }).then(() => say(tr('This copy is used again.', '重新使用这份副本。')), (failure) => say(errorText(failure))).finally(close);
      } else act(value);
    }} />
  );
}
