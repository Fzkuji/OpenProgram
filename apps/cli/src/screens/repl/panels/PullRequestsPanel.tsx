/**
 * /pr: the open pull requests of the conversation's repository, the checks and
 * review comments of one, the automatic repair of its failed checks, the
 * merge, and closing it (openprogram/interfaces/server/websocket_actions/pull_requests.py).
 * Everything goes through `gh` on the Worker's computer, or on the machine that
 * has the project's folder.
 */
import React, { useState } from 'react';
import stripAnsi from 'strip-ansi';
import { describeProblem } from '../../../../../web/lib/git/github-problems.ts';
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

type PullRequestCommand = Extract<WsRequest, { action: `git_pull_request${string}` }>;
type Checks = PullRequestRow['checks'];

/** `gh` asks GitHub several times for one pull request. */
const LONG_MS = 120_000;
const inEnglish = (en: string) => en;

export async function pullRequestRequest<T>(client: BackendClient, command: PullRequestCommand): Promise<T> {
  const reply = await askWorker<T & { ok?: boolean; error?: string; code?: string; detail?: string }>(client, command, command.action, LONG_MS);
  if (!reply.ok) throw new Error(reply.reason);
  if (!reply.data.ok) {
    const { title, hint, command: does, link, said } = describeProblem({ ...reply.data, error: plainText(reply.data.error, 500) || 'gh gave no answer' }, inEnglish);
    throw new Error([said ? `${title}: ${said}` : title, hint, does && `${command.machine_id ? `on ${command.machine_id}: ` : ''}$ ${does}`, link?.url].filter(Boolean).join('\n'));
  }
  return reply.data;
}

export const checksText = (checks: Checks): string => {
  if (!checks) return 'no checks';
  return [
    checks.failed_count ? `${checks.failed_count} failed` : '', checks.pending ? `${checks.pending} running` : '',
    checks.passed ? `${checks.passed} passed` : '',
  ].filter(Boolean).join(', ');
};

const reviewText = (decision: string | null): string =>
  ({ APPROVED: 'approved', CHANGES_REQUESTED: 'changes requested', REVIEW_REQUIRED: 'review required' }[decision ?? ''] ?? '');

/** One pull request for the transcript: its state, checks and unresolved review comments. */
export function pullRequestText(pull: PullRequest): string {
  const open = pull.threads.filter((thread) => !thread.resolved);
  const lines = [
    `#${pull.number} ${plainText(pull.title)}`, pull.url,
    `${pull.branch} → ${pull.base} · ${pull.files} files, +${pull.additions} -${pull.deletions}`,
    [mergeState(pull, inEnglish).reason ?? 'Can be merged.', reviewText(pull.review_decision)].filter(Boolean).join(' · '),
    `Checks: ${checksText(summarizeChecks(pull.checks))}`,
    ...sortChecks(pull.checks).filter((check) => check.outcome !== 'passed').slice(0, 20)
      .map((check) => `  ${check.outcome === 'failed' ? '✗' : '…'} ${plainText(check.name)}${check.url ? `  ${check.url}` : ''}`),
  ];
  if (open.length) {
    lines.push(`Unresolved review comments: ${open.length}`);
    for (const thread of open.slice(0, 20)) {
      const last = thread.comments.at(-1);
      lines.push(`  ${thread.path}${thread.line ? `:${thread.line}` : ''}  ${last ? `${last.author}: ${plainText(last.body, 160)}` : ''}`);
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
export function changesText(number: number, changes: PullRequestChanges): string {
  const lines = [`#${number} changes ${changes.total} ${changes.total === 1 ? 'file' : 'files'}`,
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
  if (!isWhole) lines.push('', `All of it: gh pr diff ${number}`);
  return lines.join('\n');
}

const ago = (seconds: number): string => `${elapsedText(seconds, Date.now() / 1000)} ago`;

type Action = 'details' | 'changes' | 'browser' | 'review' | 'answer' | 'conflict' | 'ready' | 'draft' | 'update' | 'repair'
  | 'when-ready' | 'queue' | 'cancel-merge' | 'close' | 'reopen' | MergeMethod | 'back';
const METHODS: Record<MergeMethod, string> = { squash: 'Squash and merge', merge: 'Create a merge commit', rebase: 'Rebase and merge' };

function OnePullRequest({ client, sessionId, place, number, say, back, close, write }: PanelProps & {
  place: Place; number: number; back: () => void; write: (text: string) => void;
}) {
  const { data, error, loading, reload } = useLoaded(() => pullRequestRequest<{ pull: PullRequest; repair: PullRequestRepair }>(
    client, { action: 'git_pull_request', ...place, number }));
  const [merging, setMerging] = useState<{ method: MergeMethod; whenReady: boolean; queue?: boolean } | null>(null);
  const [working, setWorking] = useState(false);
  const title = `Pull request #${number}`;
  if (!data) {
    return error && !loading
      ? <PanelNote title={title} tone="error" lines={error.split('\n')} onClose={back} />
      : <PanelNote title={title} lines={['Asking GitHub…']} onClose={back} />;
  }
  if (working) return <PanelNote title={title} lines={['Asking GitHub…']} onClose={back} />;
  const { pull, repair } = data;
  const state = mergeState(pull, inEnglish);
  const change = (command: PullRequestCommand, done: string, failed: string) => {
    setWorking(true);
    pullRequestRequest(client, command).then(() => say(done), (failure) => say(`${failed}: ${errorText(failure)}`))
      .finally(() => { setWorking(false); reload(); });
  };
  if (merging) {
    return (
      <Confirm
        title={merging.queue ? `Add #${number} to the merge queue of ${pull.base}?`
          : `${METHODS[merging.method]} #${number} into ${pull.base}${merging.whenReady ? ' as soon as its requirements are met' : ''}?`}
        yesLabel={merging.queue ? 'Add' : 'Merge'} noLabel="Cancel" defaultYes={false}
        onCancel={() => setMerging(null)}
        onConfirm={() => {
          setMerging(null);
          change(
            { action: 'git_pull_request_merge', ...place, number, method: merging.method, head: pull.head,
              ...(merging.whenReady ? { when_ready: true } : {}), ...(merging.queue ? { queue: true } : {}) },
            merging.queue ? `#${number} is in the merge queue, or enters it when its checks have passed.` : merging.whenReady ? `GitHub merges #${number} when its requirements are met.` : `#${number} was merged into ${pull.base}.`,
            `#${number} was not merged`,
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
    { label: 'Show checks and review comments', description: checksText(summarizeChecks(pull.checks)), value: 'details' },
    { label: 'Show the changes', description: `${pull.files} files, +${pull.additions} -${pull.deletions}`, value: 'changes' },
    { label: 'Open on GitHub', description: pull.url, value: 'browser' },
    { label: 'Review with the agent', description: 'writes the message, you send it', value: 'review' },
    ...(open.length ? [{
      label: 'Answer the review with the agent', description: `${open.length} unresolved comments · writes the message, you send it`, value: 'answer' as const,
    }] : []),
    ...(isOpen || repair.on ? [{
      label: repair.on ? 'Stop repairing failed checks' : 'Repair failed checks automatically',
      description: repair.on || sessionId ? repairNote(repair, sessionId ?? null, ago, inEnglish) : 'send a message in this conversation first',
      value: 'repair' as const,
    }] : []),
    ...(isOpen && isConflicting ? [{ label: 'Resolve the conflicts with the agent', description: 'writes the message, you send it', value: 'conflict' as const }] : []),
    ...(isOpen && pull.can_update_branch && !pull.queue ? [{ label: `Update the branch from ${pull.base}`, value: 'update' as const }] : []),
    ...(isOpen && pull.can_edit && !pull.queue ? [pull.is_draft
      ? { label: 'Mark as ready for review', value: 'ready' as const } : { label: 'Turn into a draft', value: 'draft' as const }] : []),
    ...(canMerge && pull.merge_queue ? [{ label: 'Add to the merge queue', description: state.reason ?? '', value: 'queue' as const }]
      : state.now ? pull.merge_methods.map((method) => ({ label: METHODS[method], description: state.reason ?? '', value: method }))
        : canMerge ? [{ label: 'Merge when ready', description: state.reason ?? '', value: 'when-ready' as const }] : []),
    ...(isOpen && (pull.auto_merge || pull.queue)
      ? [{ label: pull.queue ? 'Leave the merge queue' : 'Do not merge when ready', description: state.reason ?? '', value: 'cancel-merge' as const }] : []),
    ...(isOpen && pull.can_close && !pull.queue ? [{ label: 'Close without merging', description: 'the branch stays; it can be reopened here', value: 'close' as const }] : []),
    ...(pull.state === 'CLOSED' && pull.can_reopen ? [{ label: 'Reopen', value: 'reopen' as const }] : []),
    { label: 'Back', value: 'back' },
  ];
  return (
    <Picker
      title={`#${pull.number} ${plainText(pull.title, 100)}`}
      items={items}
      labelShare={0.45}
      onSelect={({ value }) => {
        if (value === 'back') back();
        else if (value === 'details') say(pullRequestText(pull));
        else if (value === 'changes') {
          setWorking(true);
          pullRequestRequest<PullRequestChanges>(client, { action: 'git_pull_request_changes', ...place, number })
            .then((changes) => say(changesText(number, changes)), (failure) => say(`The changes were not read: ${errorText(failure)}`))
            .finally(() => setWorking(false));
        } else if (value === 'browser') { openInBrowser(pull.url); say(pull.url); }
        else if (value === 'review' || value === 'answer' || value === 'conflict') {
          const prompt = { review: reviewPrompt, answer: answerReviewPrompt, conflict: conflictPrompt }[value];
          write(prompt(pull, inEnglish));
          close();
        } else if (value === 'ready' || value === 'draft') {
          change({ action: 'git_pull_request_ready', ...place, number, draft: value === 'draft' },
            value === 'draft' ? `#${number} is a draft.` : `#${number} is ready for review.`, 'Not changed');
        } else if (value === 'update') {
          change({ action: 'git_pull_request_update', ...place, number, head: pull.head }, `The branch of #${number} has the new commits of ${pull.base}.`, 'Not updated');
        }
        else if (value === 'close' || value === 'reopen') {
          change({ action: 'git_pull_request_state', ...place, number, open: value === 'reopen' },
            value === 'reopen' ? `#${number} is open again.` : `#${number} is closed. Its branch stays.`, 'Not changed');
        }
        else if (value === 'repair') {
          if (!repair.on && !sessionId) return;
          change(
            { action: 'git_pull_request_repair', ...place, number, on: !repair.on, session_id: sessionId },
            repair.on ? `Failed checks of #${number} are no longer repaired.`
              : `When checks of #${number} fail, a turn in this conversation repairs them, up to ${repair.max_attempts} times. /pr switches it off.`,
            'Not changed',
          );
        } else if (value === 'cancel-merge') {
          change({ action: 'git_pull_request_merge', ...place, number, method: pull.merge_method ?? 'squash', head: pull.head, cancel: true, ...(pull.queue ? { queue: true } : {}) },
            pull.queue ? `#${number} left the merge queue.` : `#${number} is no longer merged by itself.`, 'Not changed');
        } else if (value === 'when-ready') setMerging({ method: pull.merge_method ?? pull.merge_methods[0] ?? 'squash', whenReady: true });
        else if (value === 'queue') setMerging({ method: pull.merge_method ?? 'squash', whenReady: false, queue: true });
        else setMerging({ method: value, whenReady: false });
      }}
      onCancel={back}
    />
  );
}

const FILTERS: Array<{ which: PullRequestFilter; label: string }> = [
  { which: 'all', label: 'All open' }, { which: 'mine', label: 'Opened by you' }, { which: 'review', label: 'Waiting for your review' },
  { which: 'closed', label: 'Closed and merged' },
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
  if (loading) return <PanelNote title="Pull requests" lines={['Asking GitHub…']} onClose={close} />;
  // The rows of the page or filter before are not the answer to this one.
  if (error || !data) return <PanelNote title="Pull requests" tone="error" lines={[...(error ?? '').split('\n'), path]} onClose={close} />;
  const pulls = [...earlier.rows, ...data.pulls];
  const items: PickerItem<Row>[] = [
    ...pulls.map((pull) => ({
      label: `#${pull.number} ${plainText(pull.title, 120)}`,
      description: [
        pull.state === 'MERGED' ? 'merged' : '', pull.is_draft ? 'draft' : '', checksText(pull.checks), reviewText(pull.review_decision), pull.repair?.on ? 'repair on' : '', pull.author,
      ].filter(Boolean).join(' · '),
      value: { open: pull.number },
    })),
    ...(data.after ? [{ label: 'More…', description: `${pulls.length} of ${data.total}`, value: 'more' as const }] : []),
    ...FILTERS.filter((one) => one.which !== which).map((one) => ({ label: one.label, value: { which: one.which }, section: 'Show' })),
  ];
  return (
    <Picker
      key={`${which}-${earlier.after ?? ''}`}
      title={`${pulls.length ? `Pull requests · ${FILTERS.find((one) => one.which === which)!.label}` : `No ${which === 'closed' ? 'closed' : 'open'} pull requests here`}${data.repository ? ` · ${data.repository}` : ''}`}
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
