/**
 * Whether the conversation goes on by itself once a usage limit resets
 * (openprogram/runtime/conversation/limit_continuation.py). The Worker keeps
 * the continuation under the failed reply; `/continue` asks for it and
 * `/continue cancel` takes it back.
 */
import { useEffect, useRef, useState } from 'react';
import { workerJson } from '../../utils/workerApi.js';
import type { BackendClient } from '../../ws/client.js';

export interface LimitContinuation {
  reply_id: string;
  state: 'waiting' | 'cancelled' | 'off' | 'stopped' | 'expired' | 'failed' | 'not_continued';
  /** Unix seconds. */
  resets_at: number;
  continues_at: number;
  /** Continuations in a row that led to this reply. */
  count: number;
  max_in_a_row: number;
  /** With `not_continued`: who goes on with it instead. */
  why?: 'helper' | 'check_in' | 'one_shot';
}

const DAYS = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'];
const pad = (n: number) => String(n).padStart(2, '0');

function clockText(seconds: number, now: number): string {
  const at = new Date(seconds * 1000);
  const time = `${pad(at.getHours())}:${pad(at.getMinutes())}`;
  if (at.toDateString() === new Date(now * 1000).toDateString()) return time;
  return seconds - now < 7 * 86400 ? `${DAYS[at.getDay()]} ${time}` : `${at.getMonth() + 1}/${at.getDate()} ${time}`;
}

/** The line above the input, and the command that changes it. `now` is Unix seconds. */
export function limitText(view: LimitContinuation, now: number): string {
  if (view.state === 'waiting') {
    const ordinal = view.count > 0 ? ` (${view.count + 1}/${view.max_in_a_row})` : '';
    return `Usage limit · ${view.continues_at > now ? `continues automatically at ${clockText(view.continues_at, now)}${ordinal}` : 'continuing automatically'}`
      + ' · /continue cancel';
  }
  if (view.state === 'not_continued') {
    return `Usage limit · ${{
      helper: 'a sub-agent does not continue by itself; the agent that started it was told',
      check_in: 'the next check-in goes on with this',
      one_shot: 'a single run does not continue by itself; send a message to go on',
    }[view.why ?? 'one_shot']}`;
  }
  const why = {
    cancelled: 'automatic continuation cancelled', off: 'automatic continuation is off in /config',
    stopped: `stopped after ${view.max_in_a_row} automatic continuations in a row`,
    expired: 'the limit reset while OpenProgram was not running', failed: 'the conversation could not be continued automatically',
  }[view.state];
  const then = view.resets_at <= now ? '/continue goes on now' : `/continue goes on at ${clockText(view.resets_at, now)}`;
  return `Usage limit · ${why} · ${then}`;
}

export function useLimitContinuation(client: BackendClient, sessionId: string | undefined, replyId: string | undefined) {
  const [view, setView] = useState<LimitContinuation | null>(null);
  const [now, setNow] = useState(() => Date.now() / 1000);
  const url = sessionId ? `/api/sessions/${encodeURIComponent(sessionId)}/limit-continuation` : '';
  const shown = useRef('');
  shown.current = `${url}#${replyId}`;
  useEffect(() => {
    setView(null);
    if (!url || !replyId) return;
    const controller = new AbortController();
    const read = () => {
      workerJson<{ continuation: LimitContinuation | null }>(`${url}?reply_id=${encodeURIComponent(replyId)}`, { signal: controller.signal })
        .then(({ continuation }) => { if (!controller.signal.aborted) { setView(continuation ?? null); setNow(Date.now() / 1000); } })
        .catch(() => { /* the next frame or connection reads again */ });
    };
    read();
    const off = client.on((frame) => {
      if (frame.type === 'limit_continuation' && frame.data.session_id === sessionId) read();
    });
    let connected = client.getState() === 'connected';
    const offState = client.onState((state) => {
      if (state === 'connected' && !connected) read();
      connected = state === 'connected';
    });
    // The words change when the time comes.
    const clock = setInterval(() => setNow(Date.now() / 1000), 15_000);
    return () => { controller.abort(); off(); offState(); clearInterval(clock); };
  }, [client, url, sessionId, replyId]);

  const change = async (action: 'cancel' | 'continue'): Promise<LimitContinuation | null> => {
    const asked = shown.current;
    const { continuation } = await workerJson<{ continuation: LimitContinuation | null }>(url, {
      method: 'POST', body: { reply_id: replyId, action },
    });
    // The answer can come after another conversation was opened.
    if (shown.current === asked) { setView(continuation); setNow(Date.now() / 1000); }
    return continuation;
  };
  return { view, line: view ? limitText(view, now) : '', change };
}
