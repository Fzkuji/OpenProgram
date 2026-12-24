/**
 * /board: the tasks of the project, by what they need, and what can be done
 * with the chosen one (openprogram/interfaces/server/routes/project_board.py).
 * Text is typed in the input: /board add <title>, /board plan <goal>,
 * /board back <task> <what is missing>, /board limit <dollars>.
 */
import React, { useEffect, useState } from 'react';
import { Picker, type PickerItem } from '../../../components/Picker.js';
import { Confirm } from '../../../ui/Confirm.js';
import { errorText, onWorkerChange, plainText, useLoaded, workerJson, WorkerRequestError } from '../../../utils/workerApi.js';
import { PanelNote, type PanelProps } from './panel.js';
import { tr } from '../../../i18n.js';

export interface BoardTask {
  id: string; title: string; description: string; state: string; group: string; agent: string; agent_name: string | null;
  waiting_for: string[]; parent_id: string | null; parts: { done: number; total: number } | null; session_id: string | null;
  problem_text: string; problem_text_zh?: string; changes: { files?: number; branch?: string; worktree_status?: string } | null; result: string; cost_usd: number;
}
export interface Board {
  project: { id: string; name: string; worktrees: boolean }; items: BoardTask[]; running: number; spent_usd: number; held: string | null;
  limits: { max_parallel: number; budget_usd: number | null; auto_start: boolean; agent_accepts: boolean };
  coordinator: { session_id: string; working: boolean } | null;
}
type Action = 'open' | 'start' | 'stop' | 'accept' | 'keep' | 'back' | 'continue' | 'complete' | 'reopen' | 'remove' | 'restore' | 'result';
type Row = BoardTask | 'start_ready' | 'stop_all' | 'coordinator' | 'add' | 'plan' | 'limits' | 'removed';
type View = 'board' | 'removed' | 'limits' | 'parallel';
type Limit = 'parallel' | 'budget' | 'auto_start' | 'agent_accepts';

/** Merging and opening a worktree of a large repository take their time. */
const LONG_MS = 10 * 60_000;
const SECTIONS = (): Array<[string, string]> => [['attention', tr('Needs you', '需要你处理')], ['working', tr('Working', '进行中')], ['todo', tr('To do', '待办')], ['done', tr('Done', '已完成')]];
const DONE_SHOWN = 10;
const PARALLEL = [1, 2, 3, 4, 5, 6, 8, 10, 15, 20];

/** Text of several lines an agent wrote, without control characters. */
const plainLines = (value: string): string => value.replace(/[^\P{Cc}\n\t]|[\u202a-\u202e\u2066-\u2069]/gu, ' ').trim();
const problemOf = (task: BoardTask, limit?: number): string => plainText(tr(task.problem_text, task.problem_text_zh || task.problem_text), limit);

const STATES: Record<string, string> = {
  get waiting() { return tr('waits', '等待中'); }, get queued() { return tr('queued', '已排队'); }, get split() { return tr('in parts', '已拆分'); }, get sent_back() { return tr('sent back', '已退回'); }, get starting() { return tr('starting', '正在启动'); }, get working() { return tr('working', '运行中'); }, get claimed() { return tr('claimed', '已认领'); },
  get needs_input() { return tr('asks you', '向你提问'); }, get review() { return tr('to review', '待审核'); }, get failed() { return tr('failed', '失败'); }, get stopped() { return tr('stopped', '已停止'); }, get interrupted() { return tr('interrupted', '已中断'); }, get budget() { return tr('cost limit reached', '达到费用上限'); },
  get not_started() { return tr('not started', '未启动'); }, get conversation_deleted() { return tr('its conversation was deleted', '其会话已被删除'); }, get blocked() { return tr('blocked', '受阻'); },
  get removed() { return tr('removed', '已移除'); },
};

export const shortTaskId = (id: string): string => id.replace(/^wi_/, '').slice(0, 6);
export const boardPath = (projectId: string, rest = ''): string => `/api/projects/${encodeURIComponent(projectId)}/board${rest}`;
export const boardAct = (projectId: string, action: string, body: object = {}) =>
  workerJson<{ item_id: string | null; session_id: string | null }>(boardPath(projectId, `/${action}`), { method: 'POST', body, timeoutMs: LONG_MS });

/** What can be done with a task in its state, the likeliest first. */
export function taskActions(task: BoardTask): Array<{ label: string; description?: string; value: Action }> {
  const rows: Array<{ label: string; description?: string; value: Action }> = [];
  const { state } = task;
  if (state === 'removed') rows.push({ label: tr('Restore', '恢复'), description: tr('puts it back on the board', '放回看板'), value: 'restore' });
  const files = task.changes?.worktree_status === 'active' ? task.changes.files ?? 0 : 0;
  if (state === 'review') {
    rows.push({ label: tr('Accept', '验收'), description: files ? tr(`merges ${files} changed file${files === 1 ? '' : 's'} into the project`, `将 ${files} 个更改的文件合并到项目`) : '', value: 'accept' });
    if (files) rows.push({ label: tr('Accept without merging', '验收但不合并'), description: tr(`keeps the branch ${task.changes?.branch ?? ''}`, `保留分支 ${task.changes?.branch ?? ''}`), value: 'keep' });
    rows.push({ label: tr('Send back', '退回'), description: tr('say what is missing', '说明缺少的内容'), value: 'back' });
  }
  if (['stopped', 'interrupted', 'failed', 'budget', 'blocked'].includes(state)) rows.push({ label: tr('Go on', '继续'), value: 'continue' });
  if (['ready', 'sent_back', 'stopped', 'interrupted', 'failed', 'budget', 'not_started', 'conversation_deleted', 'blocked'].includes(state)) {
    rows.push({ label: state === 'ready' || state === 'sent_back' ? tr('Start', '启动') : tr('Start again', '重新启动'), description: tr('in a conversation of its own', '在它自己的会话中'), value: 'start' });
  }
  if (['starting', 'working', 'needs_input', 'queued', 'claimed'].includes(state)) rows.push({ label: state === 'queued' ? tr('Take it out of the queue', '移出队列') : tr('Stop', '停止'), value: 'stop' });
  if (task.session_id) rows.push({ label: tr('Open its conversation', '打开它的会话'), value: 'open' });
  if (task.result || task.description) rows.push({ label: tr('Show its text', '显示内容'), description: tr('the task and its result', '任务及其结果'), value: 'result' });
  if (['ready', 'sent_back', 'stopped', 'interrupted', 'failed', 'budget', 'not_started', 'conversation_deleted', 'blocked'].includes(state)) {
    rows.push({ label: tr('Mark as done', '标记为已完成'), value: 'complete' });
  }
  if (state === 'done' && !task.parts) rows.push({ label: tr('Reopen', '重新打开'), value: 'reopen' });
  if (!['starting', 'working', 'needs_input', 'claimed', 'removed'].includes(state)) rows.push({ label: tr('Remove from the board', '从看板移除'), value: 'remove' });
  return rows;
}

function describe(task: BoardTask, titles: Map<string, string>): string {
  const parts = [
    task.waiting_for.length ? tr(`waits for ${task.waiting_for.map((id) => titles.get(id) ?? id).join(', ')}`, `等待 ${task.waiting_for.map((id) => titles.get(id) ?? id).join(', ')}`) : STATES[task.state] ?? '',
    task.parts ? tr(`${task.parts.done} of ${task.parts.total} parts done`, `已完成 ${task.parts.total} 个部分中的 ${task.parts.done} 个`) : '',
    plainText(task.agent_name ?? task.agent, 40),
    task.cost_usd ? `$${task.cost_usd.toFixed(2)}` : '',
    problemOf(task, 100),
  ];
  return parts.filter(Boolean).join(' · ');
}

export function boardItems(board: Board): PickerItem<Row>[] {
  const titles = new Map(board.items.map((task) => [task.id, plainText(task.title, 60)]));
  const rows: PickerItem<Row>[] = [];
  if (board.items.some((task) => task.state === 'ready')) rows.push({ label: tr('Start every ready task', '启动所有就绪的任务'), value: 'start_ready' });
  if (board.coordinator) rows.push({ label: tr('Open the coordinator', '打开协调者'), description: board.coordinator.working ? tr('it works now', '它正在工作') : '', value: 'coordinator' });
  if (board.running || board.coordinator?.working) rows.push({ label: tr('Stop everything', '全部停止'), value: 'stop_all' });
  rows.push({ label: tr('Add a task', '添加任务'), description: '/board add <title>', value: 'add' });
  rows.push({ label: tr('Let an agent plan', '让 Agent 规划'), description: '/board plan <goal>', value: 'plan' });
  const { limits } = board;
  rows.push({
    label: tr('Limits', '限制'), value: 'limits',
    description: [
      tr(`${limits.max_parallel} at a time`, `同时 ${limits.max_parallel} 个`),
      limits.budget_usd ? `$${limits.budget_usd.toFixed(2)}` : tr('no cost limit', '不限费用'),
      limits.auto_start ? tr('ready tasks start by themselves', '自动启动就绪的任务') : '',
    ].filter(Boolean).join(' · '),
  });
  const removed = board.items.filter((task) => task.state === 'removed').length;
  if (removed) rows.push({ label: tr(`Removed tasks (${removed})`, `已移除的任务（${removed}）`), value: 'removed' });
  for (const [group, section] of SECTIONS()) {
    const found = board.items.filter((task) => task.group === group);
    for (const task of group === 'done' ? found.slice(-DONE_SHOWN) : found) {
      rows.push({ label: `${shortTaskId(task.id)}  ${plainText(task.title, 100)}`, description: describe(task, titles), value: task, section, keywords: task.id });
    }
  }
  return rows;
}

export function BoardPanel({ client, projectId, say, close, write, open }: PanelProps & {
  projectId: string; write: (text: string) => void; open: (sessionId: string) => void;
}) {
  const { data, error, loading, reload } = useLoaded((signal) => workerJson<Board>(boardPath(projectId), { signal }));
  const [chosen, setChosen] = useState<string | null>(null);
  const [shown, setShown] = useState<View>('board');
  const [asking, setAsking] = useState<'remove' | 'stop_all' | null>(null);
  const [working, setWorking] = useState('');
  useEffect(() => onWorkerChange(client, 'project_board', reload), [client, reload]);
  useEffect(() => onWorkerChange(client, 'inbox', reload), [client, reload]);

  if (working) return <PanelNote title={tr("Board", '看板')} lines={[working]} onClose={close} />;
  if (!data) {
    return error && !loading
      ? <PanelNote title={tr("Board", '看板')} tone="error" lines={[tr(`Not read: ${error}`, `未能读取：${error}`)]} onClose={close} onRetry={reload} />
      : <PanelNote title={tr("Board", '看板')} lines={[tr('Loading…', '正在加载…')]} onClose={close} />;
  }
  const task = data.items.find((one) => one.id === chosen);

  const act = (action: string, body: object, doing: string, done: string) => {
    setWorking(doing);
    boardAct(projectId, action, body)
      .then(({ item_id }) => workerJson<Board>(boardPath(projectId)).then((now) => {
        const after = now.items.find((one) => one.id === item_id);
        const name = plainText(after?.title, 80);
        if (after?.state === 'queued') say(tr(`${name}: queued; it starts when a place is free.`, `${name}：已排队，有空位时启动。`));
        else if (after?.state === 'not_started') say(tr(`${name} did not start: ${problemOf(after)}`, `${name} 未启动：${problemOf(after)}`));
        else say(done);
      }))
      .catch((failure) => say(failure instanceof WorkerRequestError && failure.code === 'merge_conflict'
        ? tr(`Not merged, nothing was changed: ${errorText(failure)}\nThe task stays to review. Send it back so that its agent resolves the conflict, or accept it without merging.`, `未合并，未做任何更改：${errorText(failure)}\n任务仍待审核。可将其退回，由它的 Agent 解决冲突；也可以验收但不合并。`)
        : tr(`Not done: ${errorText(failure)}`, `未完成：${errorText(failure)}`)))
      .finally(() => { setWorking(''); setChosen(null); reload(); });
  };

  if (asking === 'stop_all') {
    return (
      <Confirm
        title={tr("Stop every task that runs or is queued, and the coordinator? What they have done stays.", '停止所有运行中或排队的任务以及协调者？已完成的内容会保留。')}
        yesLabel={tr("Stop", '停止')} noLabel={tr("Cancel", '取消')} defaultYes={false}
        onCancel={() => setAsking(null)}
        onConfirm={() => { setAsking(null); act('stop_all', {}, tr('Stopping…', '正在停止…'), tr('Everything on the board is stopped.', '看板上的内容已全部停止。')); }}
      />
    );
  }
  if (task && asking === 'remove') {
    return (
      <Confirm
        title={tr(`Remove "${plainText(task.title, 80)}" from the board? It can be restored under Removed tasks.`, `从看板移除“${plainText(task.title, 80)}”？可在“已移除的任务”中恢复。`)}
        yesLabel={tr("Remove", '移除')} noLabel={tr("Cancel", '取消')} defaultYes={false}
        onCancel={() => setAsking(null)}
        onConfirm={() => { setAsking(null); act('remove', { item_id: task.id }, tr('Removing…', '正在移除…'), tr(`Removed ${plainText(task.title, 80)}.`, `已移除 ${plainText(task.title, 80)}。`)); }}
      />
    );
  }
  if (task) {
    const body = { item_id: task.id };
    const name = plainText(task.title, 80);
    return (
      <Picker<Action | 'list'>
        key={`${task.id}:${task.state}`}
        title={`${name} · ${STATES[task.state] ?? task.state}`}
        items={[...taskActions(task), { label: tr('Back to the board', '返回看板'), value: 'list' as const }]}
        onSelect={({ value }) => {
          switch (value) {
            case 'list': setChosen(null); return;
            case 'open': if (task.session_id) open(task.session_id); return;
            case 'back': write(`/board back ${shortTaskId(task.id)} `); close(); return;
            case 'remove': setAsking('remove'); return;
            case 'result':
              say(plainLines([task.title, task.description, task.result && tr(`Result:\n${task.result}`, `结果：\n${task.result}`)].filter(Boolean).join('\n\n')));
              setChosen(null);
              return;
            case 'accept': act('accept', body, tr('Accepting…', '正在验收…'), tr(`Accepted ${name}.`, `已验收 ${name}。`)); return;
            case 'keep': act('accept', { ...body, merge: false }, tr('Accepting…', '正在验收…'), tr(`Accepted ${name}. Its changes are on the branch ${task.changes?.branch ?? ''}.`, `已验收 ${name}。其更改位于分支 ${task.changes?.branch ?? ''}。`)); return;
            case 'start': act('start', body, tr('Starting…', '正在启动…'), tr(`Started ${name}.`, `已启动 ${name}。`)); return;
            case 'stop': act('stop', body, tr('Stopping…', '正在停止…'), tr(`Stopped ${name}.`, `已停止 ${name}。`)); return;
            case 'continue': act('continue', body, tr('Going on…', '正在继续…'), tr(`${name} goes on.`, `${name} 继续进行。`)); return;
            case 'complete': act('complete', body, tr('Marking…', '正在标记…'), tr(`${name} is done.`, `${name} 已完成。`)); return;
            case 'restore': setShown('board'); act('restore', body, tr('Restoring…', '正在恢复…'), tr(`Restored ${name}.`, `已恢复 ${name}。`)); return;
            case 'reopen': act('reopen', body, tr('Reopening…', '正在重新打开…'), tr(`Reopened ${name}.`, `已重新打开 ${name}。`)); return;
          }
        }}
        onCancel={() => setChosen(null)}
      />
    );
  }
  const { limits } = data;
  if (shown === 'removed') {
    return (
      <Picker<BoardTask>
        key="removed"
        title={tr('Removed tasks', '已移除的任务')}
        items={data.items.filter((one) => one.state === 'removed').map((one) => ({ label: `${shortTaskId(one.id)}  ${plainText(one.title, 100)}`, value: one, keywords: one.id }))}
        onSelect={({ value }) => setChosen(value.id)}
        onCancel={() => setShown('board')}
      />
    );
  }
  if (shown === 'parallel') {
    return (
      <Picker<number>
        key="parallel"
        title={tr('Tasks at the same time', '同时运行的任务数')}
        items={PARALLEL.map((count) => ({ label: String(count), description: count === limits.max_parallel ? tr('now', '当前') : '', value: count }))}
        onSelect={({ value }) => {
          setShown('limits');
          act('settings', { max_parallel: value }, tr('Saving…', '正在保存…'), tr(`At most ${value} tasks run at the same time.`, `最多同时运行 ${value} 个任务。`));
        }}
        onCancel={() => setShown('limits')}
      />
    );
  }
  if (shown === 'limits') {
    const state = (on: boolean) => on ? tr('on', '开') : tr('off', '关');
    const items: PickerItem<Limit>[] = [
      { label: tr('Tasks at the same time', '同时运行的任务数'), description: String(limits.max_parallel), value: 'parallel' },
      { label: tr('Cost limit', '费用上限'), description: `${limits.budget_usd ? `$${limits.budget_usd.toFixed(2)}` : tr('none', '不限')} · /board limit <${tr('dollars', '美元')}|none>`, value: 'budget' },
      { label: tr('Start ready tasks by themselves', '自动启动就绪的任务'), description: state(limits.auto_start), value: 'auto_start' },
      { label: tr('The coordinator accepts results', '由协调者验收结果'), description: state(limits.agent_accepts), value: 'agent_accepts' },
    ];
    return (
      <Picker<Limit>
        key="limits"
        title={tr('Limits of this board', '看板的限制')}
        items={items}
        onSelect={({ value }) => {
          if (value === 'parallel') setShown('parallel');
          else if (value === 'budget') { write('/board limit '); close(); }
          else act('settings', { [value]: !limits[value] }, tr('Saving…', '正在保存…'), tr('The limits are changed.', '限制已更改。'));
        }}
        onCancel={() => setShown('board')}
      />
    );
  }
  const title = [
    tr(`Board of ${plainText(data.project.name, 40)}`, `${plainText(data.project.name, 40)} 的看板`), tr(`${data.running} of ${limits.max_parallel} running`, `${limits.max_parallel} 个中 ${data.running} 个运行中`),
    `$${data.spent_usd.toFixed(2)}${limits.budget_usd ? tr(` of $${limits.budget_usd.toFixed(2)}`, `/$${limits.budget_usd.toFixed(2)}`) : ''}`,
    data.held === 'budget' ? tr('cost limit reached, nothing more starts (Limits)', '达到费用上限，不再启动新任务（见“限制”）') : '',
  ].filter(Boolean).join(' · ');
  return (
    <Picker<Row>
      key="board"
      title={title}
      items={boardItems(data)}
      labelShare={0.55}
      onSelect={({ value }) => {
        if (value === 'add') { write('/board add '); close(); }
        else if (value === 'plan') { write('/board plan '); close(); }
        else if (value === 'start_ready') act('start_ready', {}, tr('Starting…', '正在启动…'), tr('The ready tasks are started.', '已启动就绪的任务。'));
        else if (value === 'stop_all') setAsking('stop_all');
        else if (value === 'limits' || value === 'removed') setShown(value);
        else if (value === 'coordinator') { if (data.coordinator) open(data.coordinator.session_id); }
        else setChosen(value.id);
      }}
      onCancel={close}
    />
  );
}
