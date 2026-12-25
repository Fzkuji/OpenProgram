/** `/scheduler` for tasks that start when something happens: what came of their checks, a check now, a run now. */
import {
  activityDetail, activityWords, type EventState,
} from '../../../web/components/scheduler/event-task-model.ts';
import { errorText, plainText, workerJson } from '../utils/workerApi.js';
import { tr } from '../i18n.js';

/** A mail server or a repository may take this long. */
const CHECK_MS = 120_000;
/** The newest entries shown; the web page has the rest. */
const SHOWN = 12;

export const EVENT_VERBS = ['events', 'check', 'run'] as const;
export type EventVerb = (typeof EVENT_VERBS)[number];

const pad = (n: number) => String(n).padStart(2, '0');

/** The time of day, with the date when it is not today. */
export function timeText(seconds: number, now = Date.now()): string {
  const at = new Date(seconds * 1000);
  const time = `${pad(at.getHours())}:${pad(at.getMinutes())}`;
  return at.toDateString() === new Date(now).toDateString() ? time : `${at.getMonth() + 1}/${at.getDate()} ${time}`;
}

export function eventStateText(id: string, state: EventState, now = Date.now()): string {
  const facts = [
    state.checked_at ? tr(`checked ${timeText(state.checked_at, now)}`, `上次检查 ${timeText(state.checked_at, now)}`) : '',
    state.next_check ? tr(`next ${timeText(state.next_check, now)}`, `下次 ${timeText(state.next_check, now)}`) : '',
    tr(`${state.runs_last_hour} of ${state.most_runs} runs this hour`, `本小时已运行 ${state.runs_last_hour}/${state.most_runs} 次`),
    state.waiting ? tr(`${state.waiting} waiting`, `${state.waiting} 个等待中`) : '',
  ].filter(Boolean).join(' · ');
  const lines = [tr(`Scheduled task ${id}: ${facts}`, `定时任务 ${id}：${facts}`)];
  if (state.error) lines.push(plainText(tr(...state.error)));
  const rows = state.activity ?? [];
  if (!rows.length) lines.push(tr('Nothing has happened yet.', '还没有发生任何事件。'));
  for (const row of rows.slice(0, SHOWN)) {
    const detail = plainText(activityDetail(row, tr));
    lines.push(`  ${timeText(row.at, now)}  ${activityWords(row, tr)}${detail ? ` — ${detail}` : ''}`);
  }
  return lines.join('\n');
}

export async function eventTaskCommand(verb: EventVerb, id: string, say: (text: string) => void): Promise<void> {
  const command = `/scheduler ${verb}`;
  if (verb !== 'events') say(verb === 'check' ? tr(`Checking ${id}…`, `正在检查 ${id}…`) : tr(`Starting ${id} with the newest…`, `正在用最新内容启动 ${id}…`));
  try {
    const state = await workerJson<EventState>(
      `/api/scheduler/tasks/${encodeURIComponent(id)}/${verb}`,
      { method: verb === 'events' ? 'GET' : 'POST', timeoutMs: verb === 'events' ? undefined : CHECK_MS });
    say((state.busy ? `${tr('Another check of this task is under way.', '此任务的另一次检查正在进行。')}\n` : '') + eventStateText(id, state));
  } catch (error) {
    say(tr(`${command} failed: ${errorText(error)}`, `${command} 失败：${errorText(error)}`));
  }
}
