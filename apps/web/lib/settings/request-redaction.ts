/** The secrets hidden from model providers (openprogram/operations/request_redaction.py):
 *  those of one conversation, and what Settings shows. No reply holds a value. */
import { HttpError, jsonFetch } from "../net/fetch-client.ts";
import { REQUEST_REDACTION_URL } from "./settings-urls.ts";

export type HiddenSecret = {
  /** The placeholder's eight digits. */
  id: string;
  placeholder: string;
  kind: string;
  label: string;
  label_zh: string;
  /** What the text calls it, such as DB_PASSWORD, or "". */
  name: string;
  place: string;
  /** The outside agent on the model gateway whose request held it, or "". */
  agent: string;
  agent_name: string;
  first: number;
  last: number;
  requests: number;
};
/** "": hidden. "once": shown for one reply. */
export type SecretAllowance = "" | "once" | "project" | "always";
export type ConversationSecrets = {
  enabled: boolean;
  secrets: (HiddenSecret & { allowed: SecretAllowance; allowed_id: string })[];
  project: { id: string; name: string };
};
export type OwnEntry = { id: string; name: string; kind: "value" | "pattern"; created: number; pattern?: string; length?: number;
  /** It cannot be decrypted any more, so it hides nothing. */
  unreadable: boolean };
export type FoundSecret = { kind: string; label: string; label_zh: string; name: string; line: number; length: number };
export type AllowedValue = {
  id: string; kind: string; label: string; label_zh: string; name: string; placeholder: string;
  scope: "project" | "always"; project_id: string; project_name: string; created: number;
};
export type RedactionOverview = {
  enabled: boolean;
  summary: {
    days: number; requests: number; values: number; different: number; kept: number; kept_days: number;
    kinds: { kind: string; label: string; label_zh: string; amount: number }[];
  };
  recent: HiddenSecret[];
  own: OwnEntry[];
  allowed: AllowedValue[];
  /** Why the user's entries and allowed values are not read, and so have no effect, or "". */
  problem: string;
  /** The entry this answer's request made, "" when it was there already. */
  added?: string;
};

type Words = (en: string, zh: string) => string;
const base = (sessionId: string) => `/api/session/${encodeURIComponent(sessionId)}/hidden-secrets`;

export const readHiddenSecrets = (sessionId: string) =>
  jsonFetch<ConversationSecrets>(base(sessionId), { cache: "no-store" });

export const allowSecret = (sessionId: string, id: string, allow: SecretAllowance) =>
  jsonFetch<ConversationSecrets>(`${base(sessionId)}/${encodeURIComponent(id)}`, { method: "POST", body: JSON.stringify({ allow }) });

export const changeRedaction = (path: string, body?: unknown, method = "POST") =>
  jsonFetch<RedactionOverview>(`${REQUEST_REDACTION_URL}/${path}`, { method, ...(method === "POST" ? { body: JSON.stringify(body ?? {}) } : {}) });

/** What a request holding `text` would hide of it. The text is not stored. */
export const checkText = (text: string) =>
  jsonFetch<{ found: FoundSecret[] }>(`${REQUEST_REDACTION_URL}/check`, { method: "POST", body: JSON.stringify({ text }) });

/** Whose request a secret was hidden in, for its row. */
export const agentText = (row: HiddenSecret, text: Words) =>
  row.agent === "gateway" ? text("Model gateway", "模型网关") : row.agent_name;

/** Whether a selection can be an entry: one line, no longer than a value people pick out by hand,
 *  and not a secret the chat shows as dots (secret-mask.ts). */
export const canHide = (selected: string) => selected.length >= 6 && selected.length <= 200 && !/[\r\n•]/.test(selected);

/** Where a secret stood, for its row. */
export function placeText(place: string, text: Words): string {
  switch (place) {
    case "message": return text("in your message", "在你的消息里");
    case "reply": return text("in a reply", "在回复里");
    case "tool_result": return text("in a tool result", "在工具结果里");
    case "instructions": return text("in the instructions", "在指令里");
    case "tools": return text("in a tool's description", "在工具说明里");
    default: return text("in a request", "在请求里");
  }
}

/** Why an entry was not saved, in the reader's language. */
export function redactionError(error: unknown, text: Words): string {
  switch (error instanceof HttpError ? error.code : "") {
    case "too_short": return text("A value needs at least 6 characters: a shorter one also stands in ordinary text.", "值至少需要 6 个字符：更短的内容也会出现在普通文字里。");
    case "too_long": return text("A value has at most 8192 characters.", "值最多 8192 个字符。");
    case "too_wide": return text("A pattern starts with at least 3 characters before the first * or ?.", "模式在第一个 * 或 ? 之前至少要有 3 个字符。");
    case "pattern": return text("A pattern has no spaces, at most 200 characters and at most two *.", "模式不能有空格，最多 200 个字符、两个 *。");
    case "name": return text("The name is shown in lists, so it must not contain the value.", "名称会显示在列表里，不能包含这个值。");
    case "full": return text("At most 500 entries are kept. Remove one first.", "最多保存 500 条，请先删除一条。");
    case "no_project": return text("This conversation belongs to no project.", "这个会话不属于任何项目。");
    case "not_stored": return text(`Not saved: the file of these settings cannot be used. ${(error as HttpError).message}`, `没有保存：无法使用这些设置的文件。${(error as HttpError).message}`);
    case "not_found": return text("This entry is gone.", "这个条目已经不存在。");
    default: return error instanceof Error ? error.message : String(error);
  }
}
