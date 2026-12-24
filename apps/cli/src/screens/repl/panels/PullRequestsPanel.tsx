/**
 * /pr: the open pull requests of the conversation's repository, the checks and
 * review comments of one, the automatic repair of its failed checks, the
 * merge, and closing it (openprogram/interfaces/server/websocket_actions/pull_requests.py).
 * Everything goes through `gh` on the Worker's computer, or on the machine that
 * has the project's folder. In a folder whose origin is on a GitLab server they
 * are its merge requests, with GitLab's words.
 */
import React, { useState } from 'react';
import stripAnsi from 'strip-ansi';
import { describeProblem } from '../../../../../web/lib/git/github-problems.ts';
import { capital, hostWords, type GitHost, type HostWords } from '../../../../../web/lib/git/hosts.ts';
import {
  answerReviewPrompt, conflictPrompt, mergeState, repairNote, reviewPrompt, sortChecks, summarizeChecks,
  type MergeMethod, type PullRequest, type PullRequestChanges, type PullRequestFilter, type PullRequestPage, type PullRequestRepair, type PullRequestRow,
} from '../../../../../web/lib/git/pull-requests.ts';
import { askWorker } from '../../../commands/controlRequests.js';
import { Picker, type PickerItem } from '../../../components/Picker.js';
import { Confirm } from '../../../ui/Confirm.js';
import { openInBrowser } from '../../../utils/backend.js';
import { errorText, plainText, useLoaded } from '../../../utils/workerApi.js';
import type { BackendClient, WsRequest } from '../../../ws/client.js';
import { elapsedText, PanelNote, type PanelProps } from './panel.js';
import { tr } from '../../../i18n.js';

type PullRequestCommand = Extract<WsRequest, { action: `git_pull_request${string}` }>;
type Checks = PullRequestRow['checks'];

/** `gh` asks GitHub several times for one pull request. */
const LONG_MS = 120_000;

export async function pullRequestRequest<T>(client: BackendClient, command: PullRequestCommand): Promise<T> {
  const reply = await askWorker<T & { ok?: boolean; error?: string; code?: string; detail?: string; host?: GitHost }>(client, command, command.action, LONG_MS);
  if (!reply.ok) throw new Error(reply.reason);
  if (!reply.data.ok) {
    const { title, hint, command: does, link, said, fix } = describeProblem({ ...reply.data, error: plainText(reply.data.error, 500) || tr('gh gave no answer', 'gh 没有响应') }, tr);
    const address = reply.data.host?.address ?? reply.data.host?.host ?? '';
    const here = fix && { 'sign-in': `openprogram gitlab sign-in ${address}`, 'add-server': `openprogram gitlab add ${address}`,
      certificate: `openprogram gitlab add ${address} --certificate FILE` }[fix];
    throw new Error([said ? `${title}: ${said}` : title, hint, here && `$ ${here}`, does && `${command.machine_id ? tr(`on ${command.machine_id}: `, `在 ${command.machine_id} 上：`) : ''}$ ${does}`, link?.url].filter(Boolean).join('\n'));
  }
  return reply.data;
}

export const checksText = (checks: Checks): string => {
  if (!checks) return tr('no checks', '没有检查');
  return [
    checks.failed_count ? tr(`${checks.failed_count} failed`, `${checks.failed_count} 个失败`) : '', checks.pending ? tr(`${checks.pending} running`, `${checks.pending} 个运行中`) : '',
    checks.passed ? tr(`${checks.passed} passed`, `${checks.passed} 个通过`) : '',
  ].filter(Boolean).join(', ');
};

const reviewText = (decision: string | null): string =>
  ({ APPROVED: tr('approved', '已批准'), CHANGES_REQUESTED: tr('changes requested', '要求更改'), REVIEW_REQUIRED: tr('review required', '需要评审') }[decision ?? ''] ?? '');

/** A server of GitLab may not count changed lines. */
const sizeText = (pull: PullRequest): string =>
  tr(`${pull.files} files${pull.additions === null || pull.deletions === null ? '' : `, +${pull.additions} -${pull.deletions}`}`, `${pull.files} 个文件${pull.additions === null || pull.deletions === null ? '' : `, +${pull.additions} -${pull.deletions}`}`);

/** One pull request for the transcript: its state, checks and unresolved review comments. */
export function pullRequestText(pull: PullRequest): string {
  const open = pull.threads.filter((thread) => !thread.resolved);
  const lines = [
    `${hostWords(pull.host).mark}${pull.number} ${plainText(pull.title)}`, pull.url,
    `${pull.branch} → ${pull.base} · ${sizeText(pull)}`,
    [mergeState(pull, tr).reason ?? tr('Can be merged.', '可以合并。'), reviewText(pull.review_decision)].filter(Boolean).join(' · '),
    tr(`Checks: ${checksText(summarizeChecks(pull.checks))}`, `检查：${checksText(summarizeChecks(pull.checks))}`),
    ...sortChecks(pull.checks).filter((check) => check.outcome !== 'passed').slice(0, 20)
      .map((check) => `  ${check.outcome === 'failed' ? '✗' : '…'} ${plainText(check.name)}${check.url ? `  ${check.url}` : ''}`),
  ];
  if (open.length) {
    lines.push(tr(`Unresolved review comments: ${open.length}`, `未解决的评审意见：${open.length}`));
    for (const thread of open.slice(0, 20)) {
      const last = thread.comments.at(-1);
      lines.push(`  ${thread.path || tr('on the whole', '整体意见')}${thread.line ? `:${thread.line}` : ''}  ${last ? `${last.author}: ${plainText(last.body, 160)}` : ''}`);
    }
  }
  return lines.join('\n');
}

/** A line of a diff without what could steer the terminal: escape sequences, control and direction characters. */
const printable = (line: string): string => stripAnsi(line).replace(/[^\P{Cc}\t]|[\u202a-\u202e\u2066-\u2069]/gu, '');

const MAX_DIFF_LINES = 300;
/** The folder, and the machine that has it when it is another one. */
type Place = { path: string; machine_id?: string };

/** The changed files for the transcript, with their diffs as long as those are short enough to read there. */
export function changesText(number: number, changes: PullRequestChanges, words: HostWords = hostWords(null), url = ''): string {
  const lines = [tr(`${words.mark}${number} changes ${changes.total} ${changes.total === 1 ? 'file' : 'files'}`, `${words.mark}${number} 更改了 ${changes.total} 个文件`),
    ...changes.files.map((file) => `  +${file.added} -${file.removed}  ${plainText(file.old_path ? `${file.old_path} → ${file.path}` : file.path)}`)];
  let left = MAX_DIFF_LINES;
  let isWhole = changes.files.length === changes.total;
  for (const file of changes.files) {
    const diff = file.diff?.split('\n') ?? [];
    if (diff.length > left) { isWhole = false; continue; }
    if (!diff.length) continue;
    left -= diff.length;
    lines.push('', plainText(file.path), ...diff.map(printable));
  }
  if (!isWhole) lines.push('', words.isGitLab ? tr(`All of it: ${url}/diffs`, `查看全部：${url}/diffs`) : tr(`All of it: gh pr diff ${number}`, `查看全部：gh pr diff ${number}`));
  return lines.join('\n');
}

const ago = (seconds: number): string => tr(`${elapsedText(seconds, Date.now() / 1000)} ago`, `${elapsedText(seconds, Date.now() / 1000)}前`);

type Action = 'details' | 'changes' | 'browser' | 'approve' | 'unapprove' | 'review' | 'answer' | 'conflict' | 'ready' | 'draft' | 'update' | 'repair'
  | 'when-ready' | 'queue' | 'cancel-merge' | 'close' | 'reopen' | MergeMethod | 'back';
const METHODS: Record<MergeMethod, string> = { get squash() { return tr('Squash and merge', '压缩合并'); }, get merge() { return tr('Create a merge commit', '创建合并提交'); }, get rebase() { return tr('Rebase and merge', '变基合并'); } };
const methodText = (pull: PullRequest, method: MergeMethod): string =>
  (method === 'merge' && pull.merge_style === 'ff' ? tr('Fast-forward merge', '快进合并') : METHODS[method]);

function OnePullRequest({ client, sessionId, place, number, say, back, close, write }: PanelProps & {
  place: Place; number: number; back: () => void; write: (text: string) => void;
}) {
  const { data, error, loading, reload } = useLoaded(() => pullRequestRequest<{ pull: PullRequest; repair: PullRequestRepair }>(
    client, { action: 'git_pull_request', ...place, number }));
  const [merging, setMerging] = useState<{ method: MergeMethod; whenReady: boolean; queue?: boolean } | null>(null);
  const [approving, setApproving] = useState(false);
  const [working, setWorking] = useState(false);
  const { isGitLab, one, mark, service, zh } = hostWords(data?.pull.host);
  const id = `${mark}${number}`;
  const queueZh = isGitLab ? '合并列车' : '合并队列';
  const title = data ? tr(`${capital(one)} ${id}`, `${zh} ${id}`) : tr(`Number ${number}`, `编号 ${number}`);
  if (!data) {
    return error && !loading
      ? <PanelNote title={title} tone="error" lines={error.split('\n')} onClose={back} />
      : <PanelNote title={title} lines={[tr('Reading it…', '正在读取…')]} onClose={back} />;
  }
  if (working) return <PanelNote title={title} lines={[tr(`Asking ${service}…`, `正在询问 ${service}…`)]} onClose={back} />;
  const { pull, repair } = data;
  const state = mergeState(pull, tr);
  const change = (command: PullRequestCommand, done: string, failed: string) => {
    setWorking(true);
    pullRequestRequest(client, command).then(() => say(done), (failure) => say(`${failed}: ${errorText(failure)}`))
      .finally(() => { setWorking(false); reload(); });
  };
  if (approving) {
    return (
      <Confirm
        title={tr(`Approve ${id} at the commit ${pull.head.slice(0, 8)}?`, `批准 ${id} 的提交 ${pull.head.slice(0, 8)}？`)}
        yesLabel={tr('Approve', '批准')} noLabel={tr('Cancel', '取消')} defaultYes={false}
        onCancel={() => setApproving(false)}
        onConfirm={() => {
          setApproving(false);
          change({ action: 'git_pull_request_review', ...place, number, verdict: 'approve', head: pull.head, body: '' },
            tr(`You approved ${id}.`, `你已批准 ${id}。`), tr(`${id} was not approved`, `${id} 未批准`));
        }}
      />
    );
  }
  if (merging) {
    return (
      <Confirm
        title={merging.queue ? tr(`Add ${id} to the merge ${isGitLab ? 'train' : 'queue'} of ${pull.base}?`, `将 ${id} 加入 ${pull.base} 的${queueZh}？`)
          : tr(`${methodText(pull, merging.method)} ${id} into ${pull.base}${merging.whenReady ? ' as soon as its requirements are met' : ''}?`, `${methodText(pull, merging.method)}：${id} → ${pull.base}${merging.whenReady ? '（满足要求后立即执行）' : ''}？`)}
        yesLabel={merging.queue ? tr('Add', '加入') : tr('Merge', '合并')} noLabel={tr("Cancel", '取消')} defaultYes={false}
        onCancel={() => setMerging(null)}
        onConfirm={() => {
          setMerging(null);
          change(
            { action: 'git_pull_request_merge', ...place, number, method: merging.method, head: pull.head,
              ...(merging.whenReady ? { when_ready: true } : {}), ...(merging.queue ? { queue: true } : {}) },
            merging.queue ? tr(`${id} is in the merge ${isGitLab ? 'train' : 'queue'}, or enters it when its checks have passed.`, `${id} 已在${queueZh}中，或在检查通过后加入。`) : merging.whenReady ? tr(`${service} merges ${id} when its requirements are met.`, `${service} 会在满足要求后合并 ${id}。`) : tr(`${id} was merged into ${pull.base}.`, `${id} 已合并到 ${pull.base}。`),
            tr(`${id} was not merged`, `${id} 未合并`),
          );
        }}
      />
    );
  }
  const open = pull.threads.filter((thread) => !thread.resolved);
  const isOpen = pull.state === 'OPEN';
  const isConflicting = pull.mergeable === 'CONFLICTING' || pull.merge_state === 'DIRTY';
  const canMerge = state.now || (state.whenReady && !pull.auto_merge);
  const items: PickerItem<Action>[] = [
    { label: tr('Show checks and review comments', '显示检查和评审意见'), description: checksText(summarizeChecks(pull.checks)), value: 'details' },
    { label: tr('Show the changes', '显示更改'), description: sizeText(pull), value: 'changes' },
    { label: tr(`Open on ${service}`, `在 ${service} 上打开`), description: pull.url, value: 'browser' },
    ...(isOpen && !pull.own && pull.can_comment !== false ? [pull.approved_by_you
      ? { label: tr('Revoke your approval', '撤销你的批准'), value: 'unapprove' as const }
      : { label: tr('Approve', '批准'), description: tr('the commit whose checks and changes are shown here', '即此处显示其检查和更改的提交'), value: 'approve' as const }] : []),
    { label: tr('Review with the agent', '让 Agent 评审'), description: tr('writes the message, you send it', '由它写好消息，由你发送'), value: 'review' },
    ...(open.length ? [{
      label: tr('Answer the review with the agent', '让 Agent 回应评审意见'), description: tr(`${open.length} unresolved comments · writes the message, you send it`, `${open.length} 条未解决的意见 · 由它写好消息，由你发送`), value: 'answer' as const,
    }] : []),
    ...(isOpen || repair.on ? [{
      label: repair.on ? tr('Stop repairing failed checks', '停止修复失败的检查') : tr('Repair failed checks automatically', '自动修复失败的检查'),
      description: repair.on || sessionId ? repairNote(repair, sessionId ?? null, ago, tr) : tr('send a message in this conversation first', '请先在此会话中发送一条消息'),
      value: 'repair' as const,
    }] : []),
    ...(isOpen && isConflicting ? [{ label: tr('Resolve the conflicts with the agent', '让 Agent 解决冲突'), description: tr('writes the message, you send it', '由它写好消息，由你发送'), value: 'conflict' as const }] : []),
    ...(isOpen && pull.can_update_branch && !pull.queue ? [{ label: isGitLab ? tr(`Rebase the branch onto ${pull.base}`, `将分支变基到 ${pull.base}`) : tr(`Update the branch from ${pull.base}`, `从 ${pull.base} 更新分支`), value: 'update' as const }] : []),
    ...(isOpen && pull.can_edit && !pull.queue ? [pull.is_draft
      ? { label: tr('Mark as ready for review', '标记为可评审'), value: 'ready' as const } : { label: tr('Turn into a draft', '转为草稿'), value: 'draft' as const }] : []),
    ...(canMerge && pull.merge_queue ? [{ label: tr(`Add to the merge ${isGitLab ? 'train' : 'queue'}`, `加入${queueZh}`), description: state.reason ?? '', value: 'queue' as const }]
      : state.now ? [
        ...pull.merge_methods.map((method) => ({ label: methodText(pull, method), description: state.reason ?? '', value: method })),
        ...(state.whenReady && !pull.auto_merge ? [{ label: tr('Merge when the pipeline passes', '流水线通过后合并'), value: 'when-ready' as const }] : []),
      ] : canMerge ? [{ label: tr('Merge when ready', '就绪后合并'), description: state.reason ?? '', value: 'when-ready' as const }] : []),
    ...(isOpen && (pull.auto_merge || pull.queue)
      ? [{ label: pull.queue ? tr(`Leave the merge ${isGitLab ? 'train' : 'queue'}`, `退出${queueZh}`) : tr('Do not merge when ready', '就绪后不自动合并'), description: state.reason ?? '', value: 'cancel-merge' as const }] : []),
    ...(isOpen && pull.can_close && !pull.queue ? [{ label: tr('Close without merging', '关闭而不合并'), description: tr('the branch stays; it can be reopened here', '分支会保留；可以在这里重新打开'), value: 'close' as const }] : []),
    ...(pull.state === 'CLOSED' && pull.can_reopen ? [{ label: tr('Reopen', '重新打开'), value: 'reopen' as const }] : []),
    { label: tr('Back', '返回'), value: 'back' },
  ];
  return (
    <Picker
      title={`${id} ${plainText(pull.title, 100)}`}
      items={items}
      labelShare={0.45}
      onSelect={({ value }) => {
        if (value === 'back') back();
        else if (value === 'details') say(pullRequestText(pull));
        else if (value === 'changes') {
          setWorking(true);
          pullRequestRequest<PullRequestChanges>(client, { action: 'git_pull_request_changes', ...place, number })
            .then((changes) => say(changesText(number, changes, hostWords(pull.host), pull.url)), (failure) => say(tr(`The changes were not read: ${errorText(failure)}`, `未能读取更改：${errorText(failure)}`)))
            .finally(() => setWorking(false));
        } else if (value === 'browser') { openInBrowser(pull.url); say(pull.url); }
        else if (value === 'approve') setApproving(true);
        else if (value === 'unapprove') {
          change({ action: 'git_pull_request_review', ...place, number, verdict: 'unapprove', head: pull.head, body: '' },
            tr(`Your approval of ${id} is taken back.`, `已撤销你对 ${id} 的批准。`), tr('Not changed', '未更改'));
        }
        else if (value === 'review' || value === 'answer' || value === 'conflict') {
          const prompt = { review: reviewPrompt, answer: answerReviewPrompt, conflict: conflictPrompt }[value];
          write(prompt(pull, tr));
          close();
        } else if (value === 'ready' || value === 'draft') {
          change({ action: 'git_pull_request_ready', ...place, number, draft: value === 'draft' },
            value === 'draft' ? tr(`${id} is a draft.`, `${id} 是草稿。`) : tr(`${id} is ready for review.`, `${id} 可以评审。`), tr('Not changed', '未更改'));
        } else if (value === 'update') {
          change({ action: 'git_pull_request_update', ...place, number, head: pull.head }, isGitLab ? tr(`The branch of ${id} is rebased onto ${pull.base}. This folder keeps the old commits: git pull --rebase.`, `${id} 的分支已变基到 ${pull.base}。此文件夹仍保留旧提交：git pull --rebase。`) : tr(`The branch of ${id} has the new commits of ${pull.base}.`, `${id} 的分支已包含 ${pull.base} 的新提交。`), tr('Not updated', '未更新'));
        }
        else if (value === 'close' || value === 'reopen') {
          change({ action: 'git_pull_request_state', ...place, number, open: value === 'reopen' },
            value === 'reopen' ? tr(`${id} is open again.`, `${id} 已重新打开。`) : tr(`${id} is closed. Its branch stays.`, `${id} 已关闭，分支保留。`), tr('Not changed', '未更改'));
        }
        else if (value === 'repair') {
          if (!repair.on && !sessionId) return;
          change(
            { action: 'git_pull_request_repair', ...place, number, on: !repair.on, session_id: sessionId },
            repair.on ? tr(`Failed checks of ${id} are no longer repaired.`, `不再修复 ${id} 失败的检查。`)
              : tr(`When checks of ${id} fail, a turn in this conversation repairs them, up to ${repair.max_attempts} times. /pr switches it off.`, `${id} 的检查失败时，会在此会话中启动任务修复，最多 ${repair.max_attempts} 次。/pr 可关闭。`),
            tr('Not changed', '未更改'),
          );
        } else if (value === 'cancel-merge') {
          change({ action: 'git_pull_request_merge', ...place, number, method: pull.merge_method ?? 'squash', head: pull.head, cancel: true, ...(pull.queue ? { queue: true } : {}) },
            pull.queue ? tr(`${id} left the merge ${isGitLab ? 'train' : 'queue'}.`, `${id} 已退出${queueZh}。`) : tr(`${id} is no longer merged by itself.`, `${id} 不再自动合并。`), tr('Not changed', '未更改'));
        } else if (value === 'when-ready') setMerging({ method: pull.merge_method ?? pull.merge_methods[0] ?? 'squash', whenReady: true });
        else if (value === 'queue') setMerging({ method: pull.merge_method ?? 'squash', whenReady: false, queue: true });
        else setMerging({ method: value, whenReady: false });
      }}
      onCancel={back}
    />
  );
}

const FILTERS: Array<{ which: PullRequestFilter; label: string }> = [
  { which: 'all', get label() { return tr('All open', '所有打开的'); } }, { which: 'mine', get label() { return tr('Opened by you', '由你创建'); } }, { which: 'review', get label() { return tr('Waiting for your review', '等待你评审'); } },
  { which: 'closed', get label() { return tr('Closed and merged', '已关闭和已合并'); } },
];
type Row = { open: number } | { which: PullRequestFilter } | 'more';

export function PullRequestsPanel({ path, machineId, number, ...panel }: PanelProps & {
  path: string; machineId?: string; number?: number; write: (text: string) => void;
}) {
  const place: Place = { path, ...(machineId ? { machine_id: machineId } : {}) };
  const { client, close } = panel;
  const [chosen, setChosen] = useState<number | undefined>(number);
  const [which, setWhich] = useState<PullRequestFilter>('all');
  /** The pages read before the one that is loaded. */
  const [earlier, setEarlier] = useState<{ rows: PullRequestRow[]; after?: string }>({ rows: [] });
  const { data, error, loading, reload } = useLoaded(() => (number === undefined ? pullRequestRequest<PullRequestPage>(client, {
    action: 'git_pull_requests', ...place, which, ...(earlier.after ? { after: earlier.after } : {}),
  }) : new Promise<never>(() => { /* the list is not shown */ })));
  if (chosen !== undefined) {
    return <OnePullRequest key={chosen} {...panel} place={place} number={chosen} back={() => (number === undefined ? setChosen(undefined) : close())} />;
  }
  const words = hostWords(data?.host);
  if (loading) return <PanelNote title={tr("Pull requests", '拉取请求')} lines={[tr('Reading them…', '正在读取…')]} onClose={close} />;
  // The rows of the page or filter before are not the answer to this one.
  if (error || !data) return <PanelNote title={tr("Pull requests", '拉取请求')} tone="error" lines={[...(error ?? '').split('\n'), path]} onClose={close} />;
  const pulls = [...earlier.rows, ...data.pulls];
  const items: PickerItem<Row>[] = [
    ...pulls.map((pull) => ({
      label: `${words.mark}${pull.number} ${plainText(pull.title, 120)}`,
      description: [
        pull.state === 'MERGED' ? tr('merged', '已合并') : '', pull.is_draft ? tr('draft', '草稿') : '', checksText(pull.checks), reviewText(pull.review_decision), pull.repair?.on ? tr('repair on', '自动修复已开启') : '', pull.author,
      ].filter(Boolean).join(' · '),
      value: { open: pull.number },
    })),
    ...(data.after ? [{ label: tr('More…', '更多…'), description: data.total === null ? tr(`${pulls.length} read`, `已读取 ${pulls.length} 个`) : tr(`${pulls.length} of ${data.total}`, `${pulls.length}/${data.total}`), value: 'more' as const }] : []),
    ...FILTERS.filter((one) => one.which !== which).map((one) => ({ label: one.label, value: { which: one.which }, section: tr('Show', '显示') })),
  ];
  return (
    <Picker
      key={`${which}-${earlier.after ?? ''}`}
      title={`${pulls.length ? `${tr(capital(words.many), words.zhLong)} · ${FILTERS.find((one) => one.which === which)!.label}` : tr(`No ${which === 'closed' ? 'closed' : 'open'} ${words.many} here`, `这里没有${which === 'closed' ? '已关闭' : '打开'}的${words.zhLong}`)}${data.repository ? ` · ${data.repository}` : ''}`}
      items={items}
      labelShare={0.55}
      onSelect={({ value }) => {
        if (value === 'more') { setEarlier({ rows: pulls, after: data.after ?? undefined }); reload(); }
        else if ('open' in value) setChosen(value.open);
        else { setEarlier({ rows: [] }); setWhich(value.which); reload(); }
      }}
      onCancel={close}
    />
  );
}
