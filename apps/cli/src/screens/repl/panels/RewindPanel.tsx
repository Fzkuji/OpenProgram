/**
 * /rewind: go back to an earlier message of the conversation, with or without
 * the files, and undo that (openprogram/interfaces/server/routes/chat_branches.py).
 * Before anything changes the panel says what goes back, what does not and why,
 * why the project has no snapshots, and which other conversation worked in the
 * folder. The wording is that of the web dialog (apps/web/lib/chat/rewind).
 */
import React, { useEffect, useMemo, useRef, useState } from 'react';
import {
  applyErrorText, blockingText, noCodeLine, observedLabels, pickerLabel, planOutcome,
  refusalText, requiredPaths, shellGapLine, skippedLine, snapshotLines, statsLine,
  type RewindMark, type RewindMode, type RewindPlan, type RewindPoint, type RewindResult,
} from '../../../../../web/lib/chat/rewind/rewind-logic.ts';
import { pointDiffStats, pointFilesLabel, pointTimeText } from '../../../../../web/lib/chat/rewind/rewind-point-stats.ts';
import { extractAttachmentMentions } from '../../../../../web/lib/chat/send/attachment-marker.ts';
import { Picker, type PickerItem } from '../../../components/Picker.js';
import { Box, Text } from '../../../runtime/index';
import { useColors } from '../../../theme/ThemeProvider.js';
import { MultiSelect } from '../../../ui/MultiSelect.js';
import { messageAgain, type PendingAttachment } from '../../../utils/attachments.js';
import { backendBase, backendFetch } from '../../../utils/backend.js';
import { usePanelWidth } from '../../../utils/useTerminalWidth.js';
import { errorText, plainText, useLoaded, workerJson, WorkerRequestError } from '../../../utils/workerApi.js';
import { PanelNote, type PanelProps } from './panel.js';
import { tr } from '../../../i18n.js';

const inEnglish = (en: string) => en;
/** Comparing or putting back the files of a large project takes minutes. */
const LONG_MS = 20 * 60_000;
/** The first look at a file, written for the model alone. */
const PREVIEW_BLOCK = /<attachment-preview[^>]*>[\s\S]*?<\/attachment-preview>/g;
const LISTED_FILES = 4;
const IMAGE_READ_MS = 20_000;

const post = <T,>(action: string, body: object, signal?: AbortSignal) =>
  workerJson<T>(`/api/chat/${action}`, { method: 'POST', body, timeoutMs: LONG_MS, signal });

/** The bytes of an image the conversation keeps, or null when they cannot be read. */
async function keptImage(path: string, sessionId: string): Promise<Buffer | null> {
  try {
    const query = new URLSearchParams({ path, session_id: sessionId });
    const answer = await backendFetch(`${backendBase()}/api/file-raw?${query}`, { signal: AbortSignal.timeout(IMAGE_READ_MS) });
    return answer.ok ? Buffer.from(await answer.arrayBuffer()) : null;
  } catch {
    return null;
  }
}

function pointLabel(point: RewindPoint): string {
  const { mentions, text } = extractAttachmentMentions((point.user_text || point.summary || '').replace(PREVIEW_BLOCK, ''));
  return plainText(pickerLabel(text, mentions.map((one) => one.filename)), 120);
}

/** Checkpoint row metadata: file count, +N −M line stats, timestamp, and code availability. */
export function pointDescription(point: RewindPoint, now: number = Date.now()): string {
  const stats = pointDiffStats(point);
  const files = stats && stats.files > 0 ? pointFilesLabel(stats.files, tr) : '';
  const diff = stats && (stats.additions > 0 || stats.deletions > 0)
    ? `+${stats.additions} −${stats.deletions}`
    : '';
  const time = pointTimeText(point, tr, now);
  const code = point.code_available === false ? tr('conversation only', '仅对话') : '';
  return [files, diff, time, code].filter(Boolean).join(' · ');
}

/** What the plan says before anything changes, a line for each fact. */
export function planLines(plan: RewindPlan): string[] {
  const outcome = planOutcome(plan, Infinity, inEnglish);
  if (outcome.kind !== 'dialog') return [];
  const { preview } = outcome;
  if (preview.kind === 'no_code') return [noCodeLine(preview.reason, inEnglish), skippedLine(plan.skipped ?? [], inEnglish)].filter(Boolean);
  const left = (plan.observed ?? []).filter((row) => row.action === 'skip');
  const labels = observedLabels(plan.observed ?? [], inEnglish);
  return [
    ...(preview.kind === 'files' ? [statsLine(preview, inEnglish), skippedLine(preview.skipped, inEnglish)] : []),
    ...left.slice(0, LISTED_FILES).map((row) => tr(`Not restored: ${labels.get(row.path)}`, `未恢复：${labels.get(row.path)}`)),
    left.length > LISTED_FILES ? tr(`${left.length - LISTED_FILES} more files are not restored.`, `另有 ${left.length - LISTED_FILES} 个文件未恢复。`) : '',
    shellGapLine(plan.shell_gaps ?? [], inEnglish),
    ...snapshotLines(plan, inEnglish),
    tr('Only changes made by edit tools are put back by themselves. Commits stay.', '只会自动还原编辑工具所做的更改。提交会保留。'),
  ].filter(Boolean);
}

/** Whether the panel is still open when an answer comes. */
function useIsOpen(): React.RefObject<boolean> {
  const isOpen = useRef(true);
  useEffect(() => { isOpen.current = true; return () => { isOpen.current = false; }; }, []);
  return isOpen;
}

/** What the rewind did, for the transcript. `message` is the one taken back, when the input does not get it. */
export function rewoundText(mode: RewindMode, result: RewindResult & { restored_paths?: string[] }, message = ''): string {
  const files = result.restored_paths?.length ?? 0;
  const put = files ? tr(`${files} ${files === 1 ? 'file was' : 'files were'} put back.`, `已还原 ${files} 个文件。`) : tr('No file was changed.', '没有更改文件。');
  return [
    mode === 'code' ? put : tr(`Rewound. ${message ? '' : tr('The message is in the input again. ', '消息已放回输入框。')}${mode === 'conversation' ? tr('Files stay as they are.', '文件保持不变。') : put}`, `已回退。${message ? '' : tr('The message is in the input again. ', '消息已放回输入框。')}${mode === 'conversation' ? tr('Files stay as they are.', '文件保持不变。') : put}`),
    skippedLine(result.skipped ?? [], inEnglish),
    ...(result.errors?.length ? [tr(`Some files were not restored: ${plainText(result.errors[0])}`, `部分文件未恢复：${plainText(result.errors[0])}`)] : []),
    mode === 'code' ? '' : tr('/rewind can undo this and bring the messages back.', '/rewind 可撤销此操作并恢复消息。'),
    message && mode !== 'code' ? tr(`The message was:\n${message}`, `原消息：\n${message}`) : '',
  ].filter(Boolean).join('\n');
}

function failureText(error: unknown): string {
  if (!(error instanceof WorkerRequestError)) return errorText(error);
  const { blocking, status } = error.body as { blocking?: Parameters<typeof blockingText>[0]; status?: string };
  return error.code === 'branch_running' && blocking
    ? blockingText(blocking, inEnglish) : applyErrorText(error.status, error.message, inEnglish, status);
}

export type GivesBack = (message: { text: string; attachments: PendingAttachment[] }) => void;
export type Reloads = (notice?: string) => void;
interface Props extends PanelProps { sessionId: string; giveBack: GivesBack; reload: Reloads }

export function RewindPanel({ sessionId, say, close, giveBack, reload }: Props) {
  const { data, error, loading, reload: again } = useLoaded(async (signal) => {
    const body = { session_id: sessionId };
    const [{ points }, { marks }] = await Promise.all([
      post<{ points: RewindPoint[] }>('rewind_points', body, signal),
      post<{ marks?: RewindMark[] }>('rewind_marks', body, signal),
    ]);
    return { points, marks: marks ?? [] };
  });
  const [chosen, setChosen] = useState<RewindPoint | null>(null);
  const [isSwitching, setSwitching] = useState(false);
  const isOpen = useIsOpen();
  const now = useMemo(() => (data ? Date.now() : 0), [data]);

  if (chosen) {
    return (
      <OnePoint
        {...{ sessionId, say, close, giveBack, reload }}
        point={chosen}
        back={() => { setChosen(null); again(); }}
      />
    );
  }
  if (isSwitching) return <PanelNote title={tr("Rewind", '回退')} lines={[tr('Reading the messages…', '正在读取消息…')]} onClose={close} />;
  if (!data) {
    return error && !loading
      ? <PanelNote title={tr("Rewind", '回退')} tone="error" lines={[tr(`Couldn't read this conversation's messages: ${error}`, `无法读取此对话的消息：${error}`)]} onClose={close} onRetry={again} />
      : <PanelNote title={tr("Rewind", '回退')} lines={[tr('Reading the messages…', '正在读取消息…')]} onClose={close} />;
  }
  // The newest mark: what it says can be switched is what the user did last.
  const mark = data.marks.filter((one) => one.available !== false).at(-1);
  const change = (one: RewindMark) => {
    const action = one.variant === 'forward' ? 'redo' : 'undo';
    setSwitching(true);
    post(`rewind_${action}`, { session_id: sessionId, edge_id: one.edge_id }).then(() => {
      const done = action === 'undo' ? tr('The rewind was undone. Files stay as they are.', '已撤销回退。文件保持不变。') : tr('Rewound again. Files stay as they are.', '已重新回退。文件保持不变。');
      say(done);
      if (isOpen.current) close();
      reload(done);
    }, (failure) => {
      say(failure instanceof WorkerRequestError && failure.status === 409 && failure.message
        ? failure.message : refusalText(action, undefined, inEnglish)!);
      if (isOpen.current) close();
    });
  };
  const items: PickerItem<RewindPoint | RewindMark>[] = [
    ...data.points.map((point) => ({
      label: pointLabel(point), description: pointDescription(point, now), value: point,
    })),
    ...(mark ? [{
      label: mark.variant === 'forward' ? tr('Redo the rewind', '重做回退') : tr('Undo the last rewind', '撤销上次回退'),
      description: mark.variant === 'forward' ? tr('files stay as they are', '文件保持不变') : tr('its messages come back, files stay', '恢复消息，文件保持不变'),
      value: mark, section: tr('Earlier rewind', '更早的回退'),
    }] : []),
  ];
  if (!items.length) return <PanelNote title={tr("Rewind", '回退')} lines={[tr('Nothing to rewind to yet.', '还没有可回退的位置。')]} onClose={close} />;
  return (
    <Picker
      key="points"
      title={tr("Rewind to before a message", '回退到某条消息之前')}
      items={items}
      labelShare={0.5}
      onSelect={({ value }) => { if ('msg_id' in value) setChosen(value); else change(value); }}
      onCancel={close}
    />
  );
}

function OnePoint({ sessionId, point, say, close, giveBack, reload, back }: Omit<Props, 'client'> & { point: RewindPoint; back: () => void }) {
  const [plan, setPlan] = useState<RewindPlan | null>(null);
  /** The files that commands changed and the user wants back too. */
  const [asked, setAsked] = useState<string[]>([]);
  const [isChoosing, setChoosing] = useState(false);
  const [isRunning, setRunning] = useState(false);
  const [failed, setFailed] = useState('');
  const isOpen = useIsOpen();
  useEffect(() => {
    const controller = new AbortController();
    setPlan(null);
    post<RewindPlan>('rewind_plan', { session_id: sessionId, msg_id: point.msg_id, restore_observed: asked }, controller.signal).then(
      (read) => { if (!controller.signal.aborted) setPlan(read); },
      (failure) => { if (!controller.signal.aborted) { setPlan({ status: 'error', transient: true }); setFailed(tr(`The files were not checked: ${errorText(failure)}`, `未能检查文件：${errorText(failure)}`)); } },
    );
    return () => controller.abort();
  }, [asked, point.msg_id, sessionId]);

  const title = tr(`Rewind to: ${pointLabel(point)}`, `回退到：${pointLabel(point)}`);
  if (isRunning) return <PanelNote title={title} lines={[tr('Rewinding. It goes on when you close this.', '正在回退。关闭此面板后仍会继续。')]} onClose={close} />;
  if (!plan) return <PanelNote title={title} lines={[tr('Checking the files…', '正在检查文件…')]} onClose={back} />;
  if (plan.transient) return <PanelNote title={title} tone="error" lines={[failed]} onClose={back} />;
  const outcome = planOutcome(plan, Infinity, inEnglish);
  if (outcome.kind === 'refuse') return <PanelNote title={title} tone="error" lines={[outcome.message]} onClose={back} />;

  const required = requiredPaths(plan);
  const optional = (plan.observed ?? []).filter((row) => row.action !== 'skip' && !required.has(row.path));
  const isTaken = (path: string) => (plan.observed ?? []).some((row) => row.path === path && row.selected);
  if (isChoosing) {
    const labels = observedLabels(plan.observed ?? [], inEnglish);
    return (
      <MultiSelect
        title={tr("Changed while a command or an outside agent ran, maybe by you: checked files go back", '在命令或外部 Agent 运行期间有更改，可能是你所做：勾选的文件会还原')}
        options={optional.map((row) => ({ label: labels.get(row.path)!, value: row.path, initiallyChecked: isTaken(row.path) }))}
        onSubmit={(paths) => { setChoosing(false); setFailed(''); setAsked(paths); }}
        onCancel={() => setChoosing(false)}
      />
    );
  }
  const apply = (mode: RewindMode) => {
    setRunning(true);
    post<RewindResult & { restored_paths?: string[] }>('rewind', {
      session_id: sessionId, msg_id: point.msg_id, plan_hash: plan.plan_hashes?.[mode], idempotency_key: plan.idempotency_key, mode,
      restore_observed: asked,
    }).then(async (result) => {
      const stored = (result.user_text || point.user_text || '').replace(PREVIEW_BLOCK, '').trim();
      const message = mode === 'code' ? null : await messageAgain(stored, (path) => keptImage(path, sessionId));
      const done = [
        rewoundText(mode, result, isOpen.current ? '' : stored),
        ...(isOpen.current && message?.unread.length ? [tr(`Not attached again, its place is in the text: ${message.unread.join(', ')}`, `未重新附加，其位置保留在文本中：${message.unread.join(', ')}`)] : []),
      ].join('\n');
      say(done);
      if (message) reload(done);
      if (!isOpen.current) return;
      close();
      if (message) giveBack({ text: message.text, attachments: message.attachments });
    }, (failure) => {
      const wasOpen = isOpen.current;
      if (!wasOpen) say(failureText(failure));
      setRunning(false);
      setFailed(failureText(failure));
      // The refused plan is spent, and one whose answer was lost may have changed the conversation.
      setAsked((paths) => [...paths]);
      if (failure instanceof WorkerRequestError && failure.status !== 409) reload(wasOpen ? undefined : failureText(failure));
    });
  };
  const hasFiles = outcome.kind === 'dialog' && outcome.preview.kind === 'files' && plan.has_changes;
  const items: PickerItem<RewindMode | 'choose' | 'back'>[] = [
    ...(hasFiles ? [{ label: tr('Files and conversation', '文件和对话'), value: 'code_and_conversation' as const }] : []),
    { label: hasFiles ? tr('Conversation only', '仅对话') : tr('Rewind the conversation', '回退对话'), description: tr('files stay as they are', '文件保持不变'), value: 'conversation' },
    ...(hasFiles ? [{ label: tr('Files only', '仅文件'), description: tr('the messages stay', '消息保留'), value: 'code' as const }] : []),
    ...(optional.length ? [{
      label: tr('Choose files that commands changed', '选择由命令更改的文件'), value: 'choose' as const,
      description: tr(`${optional.filter((row) => isTaken(row.path)).length} of ${optional.length} go back`, `还原 ${optional.length} 个中的 ${optional.filter((row) => isTaken(row.path)).length} 个`),
    }] : []),
    { label: tr('Back', '返回'), value: 'back' },
  ];
  return (
    <>
      <Facts title={title} lines={planLines(plan)} failed={failed} />
      <Picker
        key={asked.join('\n')}
        title={tr("What goes back", '要还原的内容')}
        items={items}
        labelShare={0.45}
        onSelect={({ value }) => { if (value === 'back') back(); else if (value === 'choose') setChoosing(true); else apply(value); }}
        onCancel={back}
      />
    </>
  );
}

function Facts({ title, lines, failed }: { title: string; lines: string[]; failed: string }) {
  const colors = useColors();
  const width = usePanelWidth();
  return (
    <Box flexDirection="column" paddingX={2} width={width} flexShrink={0}>
      <Text bold color={colors.primary} wrap="truncate-end">{title}</Text>
      {failed ? <Text color={colors.error} wrap="wrap">{failed}</Text> : null}
      {lines.map((line) => <Text key={line} color={colors.muted} wrap="wrap">{line}</Text>)}
    </Box>
  );
}
