/** JSON requests of the terminal's panels to the Worker, and reading again when it says something changed. */
import { useCallback, useEffect, useRef, useState } from 'react';
import { FETCH_LIMIT_MS, backendBase, backendFetch, backendRequest } from './backend.js';
import type { BackendClient } from '../ws/client.js';
import { tr } from '../i18n.js';

const MAX_REASON = 300;

/** The Worker's own sentence, as one line without control characters. */
export const plainText = (value: unknown, limit = MAX_REASON): string =>
  typeof value === 'string' ? value.replace(/[\p{Cc}\u202a-\u202e\u2066-\u2069]+/gu, ' ').trim().slice(0, limit) : '';

export class WorkerRequestError extends Error {
  constructor(message: string, readonly status: number, readonly code: string, readonly body: Record<string, unknown> = {}) { super(message); }
}

function reasonOf(status: number, body: unknown): WorkerRequestError {
  const fields = body && typeof body === 'object' ? body as Record<string, unknown> : {};
  const detail = fields.detail && typeof fields.detail === 'object' ? fields.detail as Record<string, unknown> : {};
  const code = plainText(fields.code) || plainText(detail.code);
  const refusal = fields.error && typeof fields.error === 'object' ? fields.error as Record<string, unknown> : {};
  const chinese = tr('', plainText(fields.message_zh) || plainText(refusal.message_zh) || plainText(detail.message_zh));
  const said = chinese || plainText(fields.error) || plainText(refusal.message) || plainText(fields.detail) || plainText(detail.message) || code;
  return new WorkerRequestError(said || `HTTP ${status}`, status, code || plainText(fields.error), fields);
}

/** The answer of one request. Throws `WorkerRequestError` when the Worker refuses it. */
export async function workerJson<T>(
  path: string, { method = 'GET', body, timeoutMs = 20_000, signal }: {
    method?: string; body?: unknown; timeoutMs?: number; signal?: AbortSignal;
  } = {},
): Promise<T> {
  const limit = AbortSignal.timeout(timeoutMs);
  let response: Response;
  try {
    response = await (timeoutMs < FETCH_LIMIT_MS ? backendFetch : backendRequest)(`${backendBase()}${path}`, {
      method,
      signal: signal ? AbortSignal.any([signal, limit]) : limit,
      ...(body === undefined ? {} : { headers: { 'content-type': 'application/json' }, body: JSON.stringify(body) }),
    });
  } catch {
    throw new WorkerRequestError(limit.aborted ? tr('no answer in time', '没有及时响应') : tr('not connected to OpenProgram', '未连接到 OpenProgram'), 0, limit.aborted ? 'timeout' : 'disconnected');
  }
  const answer: unknown = await response.json().catch(() => undefined);
  if (!response.ok) throw reasonOf(response.status, answer);
  if (!answer || typeof answer !== 'object') throw new WorkerRequestError(tr('the answer could not be read', '无法读取响应'), response.status, 'unreadable');
  return answer as T;
}

export const errorText = (error: unknown): string => (error instanceof Error ? error.message : String(error));

/** Calls `refresh` when the Worker announces a change of `topic`, at most once a
 *  second, and after the connection was lost. Returns its stop. */
export function onWorkerChange(client: BackendClient, topic: string, refresh: () => void, spacingMs = 1000): () => void {
  let timer: ReturnType<typeof setTimeout> | undefined;
  let last = 0;
  let connected = client.getState() === 'connected';
  const soon = () => {
    if (timer) return;
    timer = setTimeout(() => { timer = undefined; last = Date.now(); refresh(); }, Math.max(0, last + spacingMs - Date.now()));
    timer.unref?.();
  };
  const off = client.on((frame) => {
    const { type, topic: changed } = frame as { type: string; topic?: string };
    if (type === 'changed' && changed === topic) soon();
  });
  const offState = client.onState((state) => {
    if (state === 'connected' && !connected) soon();
    connected = state === 'connected';
  });
  return () => { off(); offState(); clearTimeout(timer); };
}

export interface Loaded<T> { data?: T; error?: string; loading: boolean; reload: () => void }

/** Reads with `load` when the panel opens and on `reload`; a failed read keeps what is shown. */
export function useLoaded<T>(load: (signal: AbortSignal) => Promise<T>): Loaded<T> {
  const latest = useRef(load);
  latest.current = load;
  const [state, setState] = useState<{ data?: T; error?: string; loading: boolean }>({ loading: true });
  const [turn, setTurn] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    setState((held) => ({ ...held, loading: true }));
    latest.current(controller.signal).then(
      (data) => { if (!controller.signal.aborted) setState({ data, loading: false }); },
      (error) => { if (!controller.signal.aborted) setState((held) => ({ ...held, error: errorText(error), loading: false })); },
    );
    return () => controller.abort();
  }, [turn]);
  const reload = useCallback(() => setTurn((n) => n + 1), []);
  return { ...state, reload };
}
