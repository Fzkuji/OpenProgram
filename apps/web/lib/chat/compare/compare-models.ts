/**
 * Comparing models: one message to two to four models.
 *
 * `setups` holds what is chosen above a chat's input box for its next
 * message; the message carries it as `compare`, and the choice ends when the
 * message is sent. `states` holds what became of a sent comparison: its
 * columns with their status, time, tokens and cost, read from the Worker
 * (openprogram/interfaces/server/websocket_actions/compare.py). The replies
 * themselves are transcript rows
 * (components/chat/compare/comparison-columns.tsx).
 */
import { create } from "zustand";

import { showToast } from "@/lib/format-utils/toast";
import { translateText } from "@/lib/i18n";
import { wsRequest } from "@/lib/net/ws/ws-request";
import { useSessionStore } from "@/lib/session-store";

import {
  MIN_COLUMNS, nextColumn, onlyOneModel, type CompareColumn, type CompareModel, type CompareOptions, type CompareRequest, type CompareTools,
  type Comparison, type Text,
} from "./comparison-facts.ts";

export * from "./comparison-facts.ts";

export interface CompareSetup {
  request: CompareRequest;
  /** Null until the Worker said which models there are. */
  options: CompareOptions | null;
  /** Why there are none, to show with a way to ask again. */
  error?: string;
}

interface CompareState {
  setups: Record<string, CompareSetup>;
  /** By the id of the first column's message. */
  states: Record<string, { sessionId: string; comparison: Comparison }>;
  /** The comparisons a person opened or folded, by the message shown. */
  shown: Record<string, boolean>;
}

export const useCompare = create<CompareState>(() => ({ setups: {}, states: {}, shown: {} }));

const EMPTY: CompareRequest = { columns: [], tools: "none" };

// ── before the message is sent ─────────────────────────────────────────

function setSetup(chat: string, change: (setup: CompareSetup) => CompareSetup): void {
  useCompare.setState((state) => (state.setups[chat]
    ? { setups: { ...state.setups, [chat]: change(state.setups[chat]) } } : {}));
}

/** Choose models for the next message of `chat`; `request` starts with those of an earlier choice. */
export function openCompare(chat: string, request?: CompareRequest): void {
  useCompare.setState((state) => ({
    setups: { ...state.setups, [chat]: { request: request ?? EMPTY, options: state.setups[chat]?.options ?? null } },
  }));
  void loadOptions(chat, !request);
}

/** Read the models again after a failure. */
export function reloadCompareOptions(chat: string): void {
  setSetup(chat, ({ error: _gone, ...setup }) => setup);
  void loadOptions(chat, !useCompare.getState().setups[chat]?.request.columns.length);
}

async function loadOptions(chat: string, choose: boolean): Promise<void> {
  const reply = await wsRequest<CompareOptions & CompareRequest & { ok?: boolean; error?: string }>(
    "compare_options", { session_id: chat }, "compare_options", { requestId: true }, 15_000);
  setSetup(chat, (setup) => (reply?.ok && Array.isArray(reply.models) ? {
    options: { models: reply.models, context_tokens: reply.context_tokens, reply_tokens: reply.reply_tokens },
    request: choose && !setup.request.columns.length ? { columns: reply.columns, tools: reply.tools } : setup.request,
  } : {
    ...setup,
    error: reply?.error ?? translateText("The models could not be read. Check the connection.", "无法读取模型列表，请检查连接。"),
  }));
}

export function closeCompare(chat: string): void {
  useCompare.setState((state) => {
    const { [chat]: _gone, ...setups } = state.setups;
    return { setups };
  });
}

/** `keep` leaves an open choice open. */
export function toggleCompare(chat: string, keep = false): void {
  if (!useCompare.getState().setups[chat]) openCompare(chat);
  else if (!keep) closeCompare(chat);
}

export function setCompareTools(chat: string, tools: CompareTools): void {
  setSetup(chat, (setup) => ({ ...setup, request: { ...setup.request, tools } }));
}

function changeColumns(chat: string, change: (columns: CompareColumn[]) => CompareColumn[]): void {
  setSetup(chat, (setup) => ({ ...setup, request: { ...setup.request, columns: change(setup.request.columns) } }));
}

/** A column with an effort its model offers: the one asked for, else the model's own. */
export function columnFor(models: readonly CompareModel[], model: string, effort?: string): CompareColumn {
  const found = models.find((row) => row.model === model);
  const levels = found?.thinking_levels ?? [];
  const chosen = effort && levels.includes(effort) ? effort : found?.default_effort ?? undefined;
  return chosen && levels.includes(chosen) ? { model, effort: chosen } : { model };
}

export function setCompareColumn(chat: string, index: number, model: string, effort?: string): void {
  const models = useCompare.getState().setups[chat]?.options?.models ?? [];
  changeColumns(chat, (columns) => columns.map((column, at) => (at === index ? columnFor(models, model, effort) : column)));
}

/** Add the first model that is not compared yet, else another effort of one that is. */
export function addCompareColumn(chat: string): void {
  const models = useCompare.getState().setups[chat]?.options?.models ?? [];
  changeColumns(chat, (columns) => {
    const next = nextColumn(models, columns);
    return next ? [...columns, next] : columns;
  });
}

export function removeCompareColumn(chat: string, index: number): void {
  changeColumns(chat, (columns) => columns.filter((_column, at) => at !== index));
}

/** Why the message cannot go to the chosen models yet; null when it can. A
 *  model that reads no pictures cannot answer a message with `pictures`. */
export function compareProblem(setup: CompareSetup, pictures: boolean, text: Text = translateText): string | null {
  const { columns } = setup.request;
  if (setup.options && !setup.options.models.length) {
    return text("No model is enabled. Enable models in Settings → Model Services.", "没有已启用的模型。请在“设置 → 模型服务”中启用。");
  }
  if (setup.options && onlyOneModel(setup.options.models, columns)) {
    return text("Only one model is enabled. Enable another one in Settings → Model Services.", "只启用了一个模型。请在“设置 → 模型服务”中再启用一个。");
  }
  if (columns.length < MIN_COLUMNS) return setup.options ? text("Choose at least two models.", "请至少选择两个模型。") : text("The models are being read…", "正在读取模型列表…");
  const seen = new Set(columns.map(({ model, effort }) => `${model}\n${effort ?? ""}`));
  if (seen.size < columns.length) {
    return text("The same model with the same thinking effort is chosen twice.", "同一个模型和思考强度选了两次。");
  }
  const gone = setup.options && columns.find(({ model }) => !setup.options!.models.some((row) => row.model === model));
  if (gone) return text(`${gone.model} is no longer enabled.`, `${gone.model} 已不再启用。`);
  const blind = pictures && setup.options?.models.find((row) => !row.vision && columns.some(({ model }) => model === row.model));
  return blind ? text(`${blind.name} reads no pictures. Choose another model for this message.`, `${blind.name} 不支持图片，请为这条消息换一个模型。`) : null;
}

/** The comparison the next message of `chat` carries, if one is chosen. */
export function chosenComparison(chat: string | null): CompareRequest | undefined {
  return chat ? useCompare.getState().setups[chat]?.request : undefined;
}

/** False, with a notice, while a comparison is open that cannot be sent as it is. */
export function comparisonReady(chat: string | null, pictures: boolean): boolean {
  const setup = chat ? useCompare.getState().setups[chat] : undefined;
  const problem = setup ? compareProblem(setup, pictures) : null;
  if (problem) showToast(problem, { tone: "warn" });
  return !problem;
}

// ── after it was sent ──────────────────────────────────────────────────

const REFUSALS: Record<string, [string, string]> = {
  compare_gone: ["The compared message no longer exists.", "被比较的消息已不存在。"],
  compare_no_reply: ["This model gave no reply to go on from.", "这个模型没有可以继续的回复。"],
  compare_unknown_model: ["This model is not available.", "这个模型不可用。"],
  compare_duplicate: ["This model with this thinking effort is already compared.", "这个模型和思考强度已在比较中。"],
  compare_pictures: ["This model reads no pictures, and the message has some.", "这个模型不支持图片，而消息中有图片。"],
  compare_stopped: ["It was stopped before this model was asked.", "在询问这个模型之前已停止。"],
  head_changed: ["The conversation went on meanwhile. Try again.", "对话在此期间已继续，请重试。"],
  run_active: ["This model is still answering.", "这个模型仍在回答。"],
};

type Reply = { ok?: boolean; code?: string; error?: string; error_code?: string };

function refused(reply: Reply | null, en: string, zh: string): void {
  const known = reply?.code ? REFUSALS[reply.code] : undefined;
  showToast(known ? translateText(...known) : reply?.error ? `${translateText(en, zh)} ${reply.error}` : translateText(en, zh), { tone: "error" });
}

const reading = new Map<string, Promise<Comparison | null>>();

/** Read what became of the comparison a message belongs to. Several readers of one share the request. */
export function readComparison(sessionId: string, messageId: string): Promise<Comparison | null> {
  const key = `${sessionId}\n${messageId}`;
  const active = reading.get(key);
  if (active) return active;
  const read = wsRequest<Reply & { comparison?: Comparison }>(
    "compare_state", { session_id: sessionId, message_id: messageId }, "compare_state", { requestId: true }, 10_000,
  ).then((reply) => {
    const comparison = reply?.ok ? reply.comparison : undefined;
    if (!comparison) return null;
    useCompare.setState((state) => ({ states: { ...state.states, [comparison.id]: { sessionId, comparison } } }));
    return comparison;
  }).finally(() => { reading.delete(key); });
  reading.set(key, read);
  return read;
}

/** The Worker says a column started, was stopped or was taken over: a comparison on screen is read again. */
export function onComparisonChanged(frame: { session_id?: string; id?: string } | undefined): void {
  if (!frame?.session_id || !frame.id || !useCompare.getState().states[frame.id]) return;
  const { session_id: sessionId, id } = frame;
  // A read on its way may have been answered before the change.
  const active = reading.get(`${sessionId}\n${id}`);
  if (active) void active.then(() => readComparison(sessionId, id));
  else void readComparison(sessionId, id);
}

export async function stopComparison(sessionId: string, id: string, column?: number): Promise<void> {
  const reply = await wsRequest<Reply>(
    "compare_stop", { session_id: sessionId, message_id: id, ...(column === undefined ? {} : { column }) },
    "compare_stopped", { requestId: true }, 10_000);
  if (!reply?.ok) refused(reply, "The models were not stopped.", "未能停止模型。");
}

/** Stop every model that still answers the last message of a conversation. */
export function stopComparisonOf(sessionId: string): void {
  const store = useSessionStore.getState();
  const rows = store.rowsByView[sessionId] ?? {};
  const last = [...(store.messageOrder[sessionId] ?? [])].reverse().map((id) => rows[id]).find((row) => row?.role === "user" && !row.steering);
  if (last?.compare) void stopComparison(sessionId, last.compare.id);
}

export async function retryColumn(sessionId: string, id: string, column: number, other?: CompareColumn): Promise<boolean> {
  const reply = await wsRequest<Selected>(
    "compare_retry", { session_id: sessionId, message_id: id, column, ...other }, "compare_retried", { requestId: true }, 15_000);
  if (reply?.ok) {
    // The conversation stood at the reply that is asked for again: it goes on from the new one.
    if (reply.active_branch_id) await followSelection(sessionId, reply);
    return true;
  }
  refused(reply, "The model was not asked again.", "未能重新提问。");
  return false;
}

/** Where the conversation stands after a request that selects a branch. */
type Selected = Reply & { active_branch_id?: string; head_id?: string };

async function followSelection(sessionId: string, reply: Selected): Promise<void> {
  const { onBranchCheckedOut } = await import("@/lib/runtime-bridge/session/conversations");
  onBranchCheckedOut({ ok: true, session_id: sessionId, head_msg_id: reply.head_id, active_branch_id: reply.active_branch_id });
}

/** Go on from one reply: its branch is selected, with its model and effort. */
export async function takeColumn(sessionId: string, id: string, column: number): Promise<boolean> {
  const reply = await wsRequest<Selected>(
    "compare_take", { session_id: sessionId, message_id: id, column }, "compare_taken", { requestId: true }, 15_000);
  if (!reply?.ok) {
    refused(reply, "The reply was not taken over.", "未能采用这条回复。");
    return false;
  }
  await followSelection(sessionId, reply);
  return true;
}

/** Which reply was taken over: as last read, else as the message's row says.
 *  Null when none was, undefined while that is not known. */
export function takenOf(state: Pick<CompareState, "states">, compare: { id: string; taken?: number }): number | null | undefined {
  const held = state.states[compare.id]?.comparison;
  return held ? held.taken ?? null : compare.taken;
}

export function showComparison(messageId: string, shown: boolean): void {
  useCompare.setState((state) => ({ shown: { ...state.shown, [messageId]: shown } }));
}

/** The conversation is gone: so is what was chosen and read for it. */
export function forgetComparisons(sessionId: string): void {
  closeCompare(sessionId);
  useCompare.setState((state) => ({
    states: Object.fromEntries(Object.entries(state.states).filter(([, held]) => held.sessionId !== sessionId)),
  }));
}
