/** /storage, Recordings: the tasks that were recorded, one put into the next message, or deleted. */
import React, { useState } from 'react';
import { Picker } from '../../../components/Picker.js';
import { Confirm } from '../../../ui/Confirm.js';
import { errorText, plainText, useLoaded, workerJson } from '../../../utils/workerApi.js';
import { sizeText } from './BackupPanel.js';
import { elapsedText, PanelNote, type PanelProps } from './panel.js';
import { tr } from '../../../i18n.js';

interface Recording {
  id: string; purpose: string; started_at: number; steps: number; bytes: number; recording: boolean;
  shown: number; conversations: { id: string; title: string }[];
}
interface Recordings { rows: Recording[]; usable: boolean }
export type SendsRecording = (recording: { id: string; steps: number }) => void;

const ageOf = (one: Recording) => {
  const seconds = Date.now() / 1000 - one.started_at;
  return seconds < 86400 ? elapsedText(one.started_at, Date.now() / 1000) : tr(`${Math.floor(seconds / 86400)}d`, `${Math.floor(seconds / 86400)} 天`);
};
const stepsOf = (one: Recording) => tr(`${one.steps} ${one.steps === 1 ? 'step' : 'steps'}`, `${one.steps} 步`);
const nameOf = (one: Recording) => `${one.purpose === 'routine' ? tr('for a routine', '用于 routine')
  : one.purpose === 'workflow' ? tr('for a workflow', '用于 workflow') : tr('as context', '作为上下文')} · ${stepsOf(one)}`;

function shownIn(one: Recording): string {
  if (one.recording) return tr('recording now', '正在录制');
  if (!one.shown) return tr('not used yet', '尚未使用');
  const first = one.conversations[0];
  if (!first) return tr(`shown in ${one.shown} ${one.shown === 1 ? 'conversation' : 'conversations'}`, `显示在 ${one.shown} 个会话中`);
  const title = plainText(first.title, 40) || tr('Untitled', '无标题');
  return one.shown === 1 ? tr(`shown in "${title}"`, `显示在“${title}”中`) : tr(`shown in "${title}" and ${one.shown - 1} more`, `显示在“${title}”等 ${one.shown} 个会话中`);
}

export function RecordingsList({ say, close, back, send }: Pick<PanelProps, 'say' | 'close'> & { back: () => void; send: SendsRecording }) {
  const { data, error, loading, reload } = useLoaded((signal) => workerJson<Recordings>('/api/storage/recordings', { signal }));
  const [chosen, setChosen] = useState<Recording | null>(null);
  const [deleting, setDeleting] = useState(false);
  const title = tr('Recordings of tasks', '任务录制');
  if (!data) {
    return error && !loading
      ? <PanelNote title={title} tone="error" lines={[tr(`Not read: ${error}`, `未能读取：${error}`)]} onClose={back} onRetry={reload} />
      : <PanelNote title={title} lines={[tr('Loading…', '正在加载…')]} onClose={back} />;
  }
  if (!data.rows.length) {
    return <PanelNote title={title} lines={[tr('There are no recordings. A task is recorded in the desktop App: Skills, Routines, Show a task once.', '没有录制。请在桌面 App 里录制任务：Skill 页面的 Routines 标签，“演示一遍”。')]} onClose={back} />;
  }
  if (chosen && deleting) {
    return (
      <Confirm
        title={chosen.shown
          ? tr(`Delete for good, although ${chosen.shown === 1 ? '1 conversation shows' : `${chosen.shown} conversations show`} it (${sizeText(chosen.bytes)})?`,
            `有 ${chosen.shown} 个会话显示它，仍要永久删除（${sizeText(chosen.bytes)}）？`)
          : tr(`Delete this recording for good (${sizeText(chosen.bytes)})?`, `永久删除这次录制（${sizeText(chosen.bytes)}）？`)}
        yesLabel={tr('Delete', '删除')} noLabel={tr('Cancel', '取消')} defaultYes={false}
        onCancel={() => setDeleting(false)}
        onConfirm={() => {
          setDeleting(false);
          setChosen(null);
          workerJson<{ freed: number; left: boolean }>(`/api/storage/recordings/${encodeURIComponent(chosen.id)}/delete`, { method: 'POST' })
            .then((done) => say(done.left ? tr('The recording is deleted, except files that are in use.', '录制已删除，正在使用的文件除外。') : tr(`The recording is deleted. Freed ${sizeText(done.freed)}.`, `录制已删除，释放 ${sizeText(done.freed)}。`)))
            .catch((failure) => say(tr(`The recording was not deleted: ${errorText(failure)}`, `录制未删除：${errorText(failure)}`))).finally(reload);
        }}
      />
    );
  }
  if (chosen) {
    if (chosen.recording) return <PanelNote title={nameOf(chosen)} lines={[tr('This recording goes on. Stop it in the App first.', '这次录制正在进行，请先在 App 里停止。')]} onClose={() => setChosen(null)} />;
    return (
      <Picker
        key={chosen.id}
        title={`${nameOf(chosen)} · ${sizeText(chosen.bytes)} · ${shownIn(chosen)}`}
        items={[
          ...(data.usable && chosen.steps ? [{ label: tr('Send it with the next message', '随下一条消息发送'), value: 'send' as const }] : []),
          { label: tr('Delete it', '删除它'), value: 'delete' as const },
          { label: tr('Back', '返回'), value: 'back' as const },
        ]}
        onSelect={({ value }) => {
          if (value === 'delete') { setDeleting(true); return; }
          setChosen(null);
          if (value === 'back') return;
          send({ id: chosen.id, steps: chosen.steps });
          say(tr(`The recording (${stepsOf(chosen)}) goes with your next message. Say in it what to make of it; /new first for a new conversation.`,
            `录制（${stepsOf(chosen)}）会随你的下一条消息发送。请在消息里说明要用它做什么；如需新会话，请先使用 /new。`));
          close();
        }}
        onCancel={() => setChosen(null)}
      />
    );
  }
  return (
    <Picker
      key="recordings"
      title={title}
      items={data.rows.map((one) => ({ label: `${ageOf(one).padStart(8)}  ${nameOf(one)}`, description: `${sizeText(one.bytes)} · ${shownIn(one)}`, value: one, keywords: one.id }))}
      labelShare={0.5}
      onSelect={({ value }) => setChosen(value)}
      onCancel={back}
    />
  );
}
