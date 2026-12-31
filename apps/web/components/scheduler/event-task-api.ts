/** The requests of tasks that start when something happens (`routes/execution/event_tasks.py`). */
import { errorDetailText } from "@/lib/net/error-text";
import type { EventAccount, EventSources, EventState, EventTrial, TaskEvent } from "./event-task-model";

/** A refusal with its sentence in the interface's language. */
export function refusalText(data: unknown, zh: boolean, fallback: string): string {
  const detail = (data as { error?: { message?: unknown; message_zh?: unknown } | string } | null)?.error;
  if (zh && detail && typeof detail === "object" && typeof detail.message_zh === "string") return detail.message_zh;
  return errorDetailText(detail && typeof detail === "object" ? detail.message ?? detail : detail, fallback);
}

async function ask<T>(path: string, zh: boolean, init: { method?: string; body?: unknown; signal?: AbortSignal } = {}): Promise<T> {
  const fallback = zh ? "请求失败" : "The request failed";
  const response = await fetch(`/api/scheduler/${path}`, {
    method: init.method ?? "GET",
    signal: init.signal,
    ...(init.body === undefined ? {} : { headers: { "Content-Type": "application/json" }, body: JSON.stringify(init.body) }),
  });
  const data = await response.json().catch(() => null) as unknown;
  if (!response.ok) throw new Error(refusalText(data, zh, fallback));
  return data as T;
}

const task = (id: string) => `tasks/${encodeURIComponent(id)}`;
const account = (id: string) => `event-accounts/${encodeURIComponent(id)}`;

export const readSources = (zh: boolean, signal?: AbortSignal) => ask<EventSources>("event-sources", zh, { signal });
export const tryEvent = (event: TaskEvent, zh: boolean, signal?: AbortSignal) =>
  ask<EventTrial>("event-sources/try", zh, { method: "POST", body: event, signal });
export const readState = (id: string, zh: boolean, signal?: AbortSignal) => ask<EventState>(`${task(id)}/events`, zh, { signal });
export const checkNow = (id: string, zh: boolean) => ask<EventState>(`${task(id)}/check`, zh, { method: "POST" });
/** Start a task of any type now; an event task answers with its state. */
export const runNow = (id: string, zh: boolean) => ask<EventState>(`${task(id)}/run`, zh, { method: "POST" });
export const readFolders = (id: string, zh: boolean, signal?: AbortSignal) => ask<string[]>(`${account(id)}/folders`, zh, { signal });
export const saveAccount = (id: string | null, fields: Record<string, unknown>, zh: boolean) =>
  ask<EventAccount>(id ? account(id) : "event-accounts", zh, { method: id ? "PATCH" : "POST", body: fields });
export const removeAccount = (id: string, zh: boolean) => ask<{ ok: boolean }>(account(id), zh, { method: "DELETE" });
