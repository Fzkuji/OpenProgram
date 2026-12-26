/**
 * A comparison of models as the Worker describes it, what it costs and what
 * its columns say. Without imports from the web client's own modules, so the
 * terminal interface uses it too (apps/cli/src/screens/repl/panels/ComparePanel.tsx).
 */
import { formatElapsed } from "../../format-utils/elapsed-text.ts";
import { formatTokens } from "../../format-utils/token-count.ts";

export type Text = (en: string, zh: string) => string;

export const MIN_COLUMNS = 2;
export const MAX_COLUMNS = 4;

export interface CompareColumn {
  /** `provider/model`. */
  model: string;
  effort?: string;
}
export type CompareTools = "none" | "read_only";
/** The `compare` field of a message. */
export interface CompareRequest { columns: CompareColumn[]; tools: CompareTools }

/** A model that can be chosen, with its price per million tokens. */
export interface CompareModel {
  model: string;
  name: string;
  provider: string;
  provider_label: string;
  vision: boolean;
  /** Tokens it can read; 0 when nothing is known. */
  context_window?: number;
  thinking_levels: string[];
  default_effort: string | null;
  price_in: number | null;
  price_out: number | null;
  /** Paid for by a plan: its calls cost nothing more. */
  included: boolean;
  /** False when its provider cannot answer now (signed out, no key). */
  ready: boolean;
}
export interface CompareOptions {
  models: CompareModel[];
  /** The tokens the models read before the message, and those a reply is counted with. */
  context_tokens: number;
  reply_tokens: number;
}

export type ColumnStatus = "running" | "done" | "failed" | "stopped" | "interrupted" | "not_started" | "gone";
export interface ComparedColumn {
  model: string;
  name: string;
  effort?: string | null;
  msg_id?: string | null;
  reply_id?: string;
  branch_id?: string | null;
  status: ColumnStatus;
  error?: string;
  error_zh?: string;
  started_at?: number | null;
  finished_at?: number | null;
  tokens?: { input: number; output: number };
  /** Null when no price is known. */
  cost_usd?: number | null;
  included: boolean;
  reads_pictures: boolean;
}
export interface Comparison {
  id: string;
  tools: CompareTools;
  /** The message has pictures. */
  pictures: boolean;
  /** The place of the column the person chose to go on from. */
  taken?: number | null;
  columns: ComparedColumn[];
}

/** English text has about four characters to a token, Chinese about one and a half. */
export function roughTokens(value: string): number {
  const wide = (value.match(/[\u2e80-\u9fff\uac00-\ud7af\uff00-\uffef]/g) ?? []).length;
  return Math.ceil((value.length - wide) / 4 + wide / 1.5);
}

/** What a picture is counted with (runtime/context/token_accounting/tokens.py). */
const PICTURE_TOKENS = 1600;

/** An effort of a compared model, or a model, that can be added; null when every one is there. */
export function nextColumn(models: readonly CompareModel[], columns: readonly CompareColumn[]): CompareColumn | null {
  if (columns.length >= MAX_COLUMNS) return null;
  const free = models.filter((row) => !columns.some((column) => column.model === row.model));
  const next = free.find((row) => row.ready) ?? free[0];
  if (next) return { model: next.model, ...(next.default_effort && next.thinking_levels.includes(next.default_effort) ? { effort: next.default_effort } : {}) };
  for (const { model, thinking_levels } of models) {
    const effort = thinking_levels.find((level) => !columns.some((column) => column.model === model && column.effort === level));
    if (effort) return { model, effort };
  }
  return null;
}

/** With one model of one effort there is nothing to compare it with. */
export function onlyOneModel(models: readonly CompareModel[], columns: readonly CompareColumn[]): boolean {
  return models.length === 1 && columns.length < MIN_COLUMNS && !nextColumn(models, columns);
}

/** What keeps the models from reading `files`, attached or named with @ in `message`: they
 *  are read with tools. Pictures go with the message. Null when nothing does. */
export function filesNote(tools: CompareTools, message: string, files: number, text: Text): string | null {
  if (tools !== "none" || (!files && !/(^|\s)@[^\s@]/.test(message))) return null;
  return text("Without tools the models see only the names of the files. Choose read-only tools.", "不使用工具时，模型只能看到文件名。请选择只读工具。");
}

export interface CompareEstimate {
  /** For the columns that are charged per token and have a known price. */
  usd: number;
  charged: number;
  included: number;
  unknown: number;
}

/** About what the message costs with the chosen models. */
export function estimateComparison(options: CompareOptions | null, columns: readonly CompareColumn[], message: string, pictures = 0): CompareEstimate {
  const estimate: CompareEstimate = { usd: 0, charged: 0, included: 0, unknown: 0 };
  if (!options) return estimate;
  const read = options.context_tokens + roughTokens(message) + pictures * PICTURE_TOKENS;
  for (const { model } of columns) {
    const row = options.models.find((item) => item.model === model);
    if (row?.included) estimate.included += 1;
    else if (row?.price_in == null || row.price_out == null) estimate.unknown += 1;
    else {
      estimate.charged += 1;
      estimate.usd += (read * row.price_in + options.reply_tokens * row.price_out) / 1_000_000;
    }
  }
  return estimate;
}

export function formatUsd(usd: number): string {
  if (usd === 0) return "$0";
  return usd < 0.0001 ? "<$0.0001" : `$${usd.toFixed(usd < 0.01 ? 4 : usd < 1 ? 3 : 2)}`;
}

/** "About $0.012 · 1 in a plan · price of 1 unknown". */
export function estimateText(estimate: CompareEstimate, text: Text): string {
  return [
    estimate.charged ? text(`About ${formatUsd(estimate.usd)}`, `约 ${formatUsd(estimate.usd)}`) : "",
    estimate.included ? text(`${estimate.included} covered by a plan`, `${estimate.included} 个在套餐内`) : "",
    estimate.unknown ? text(`${estimate.unknown} without a known price`, `${estimate.unknown} 个价格未知`) : "",
  ].filter(Boolean).join(" · ");
}

function statusText(column: ComparedColumn, text: Text): string {
  switch (column.status) {
    case "running": return "";
    case "done": return "";
    case "failed": return text("Failed", "失败");
    case "stopped": return text("Stopped", "已停止");
    case "interrupted": return text("Interrupted", "已中断");
    case "not_started": return text("Not started", "未开始");
    case "gone": return text("Not in this conversation", "不在此对话中");
  }
}

/** Why a column shows no reply. `error` is the Worker's reason, when it gave one. */
export function withoutReply(column: ComparedColumn, text: Text): string {
  if (column.error) return text(column.error, column.error_zh || column.error);
  switch (column.status) {
    case "running": return text("Waiting for the reply…", "正在等待回复…");
    case "stopped": return text("Stopped before this model wrote anything.", "在这个模型写出内容之前已停止。");
    case "interrupted": return text("OpenProgram stopped while this model was answering.", "OpenProgram 在这个模型回答时停止了。");
    case "not_started": return text("OpenProgram stopped before this model was asked.", "OpenProgram 在询问这个模型之前已停止。");
    case "gone": return text("This reply was deleted, or it stayed in the conversation this one was copied from.", "这条回复已被删除，或留在此对话的来源对话中。");
    default: return text("The model gave no reply.", "模型没有给出回复。");
  }
}

/** Seconds, tokens and cost of a column, as far as they are known. */
export function columnFacts(column: ComparedColumn, now: number, text: Text): string {
  const end = column.finished_at ?? (column.status === "running" ? now / 1000 : null);
  return [
    statusText(column, text),
    column.started_at && end ? formatElapsed(end - column.started_at, text) : "",
    column.tokens ? text(`${formatTokens(column.tokens.input)} in, ${formatTokens(column.tokens.output)} out`,
      `输入 ${formatTokens(column.tokens.input)}，输出 ${formatTokens(column.tokens.output)}`) : "",
    !column.tokens ? "" : column.included ? text("covered by your plan", "在套餐内")
      : column.cost_usd == null ? text("price unknown", "价格未知") : formatUsd(column.cost_usd),
  ].filter(Boolean).join(" · ");
}
