/** The knowledge collections as the Worker answers them
 *  (openprogram/interfaces/server/routes/catalog/knowledge.py), and the words for their states. */
import { jsonFetch } from "@/lib/net/fetch-client";
import type { Place } from "@/lib/files/file-place";
import { countText, type Text } from "@/lib/i18n/format";

export type { Text };
export type SourceKind = "file" | "folder" | "page" | "note";
export type CollectionStatus = "empty" | "updating" | "interrupted" | "failed" | "attention" | "ready";

export interface Progress {
  phase: "queued" | "waiting" | "elsewhere" | "listing" | "reading" | "fetching" | "cleaning";
  done: number;
  total: number;
  file: string;
  /** Where the reader is in a long PDF; 0 for other documents. */
  page?: number;
  pages?: number;
}

export interface KnowledgeSource {
  id: string;
  kind: SourceKind;
  /** The path or web address; "" for a note. */
  target: string;
  title: string;
  state: "waiting" | "ready" | "missing" | "failed";
  reason: string;
  reason_zh: string;
  checked_at: number;
  /** Files of a folder whose kind is not read. */
  left_out: number;
  documents: number;
  not_read: number;
  size: number;
  /** The collection holds it itself (a note, a file sent from a browser): taking it out deletes it. */
  kept: boolean;
}

export interface Collection {
  id: string;
  name: string;
  description: string;
  everywhere: boolean;
  projects: string[];
  agents: string[];
  status: CollectionStatus;
  running: Progress | null;
  error: { code: string; message: string; message_zh: string } | null;
  /** The person ended the last update: it does not go on by itself. */
  stopped?: boolean;
  documents: number;
  not_read: number;
  size: number;
  checked_at: number;
  /** When a source or a field last changed. */
  updated_at?: number;
  sources: KnowledgeSource[];
}

export interface RemovedCollection { id: string; name: string; removed_at: number; sources: number }
export interface KnowledgeList {
  collections: Collection[];
  removed: RemovedCollection[];
  /** Folders of collections whose record is damaged. */
  unreadable: string[];
  kept_days: number;
}

export interface KnowledgeDocument {
  id: number; source: string; path: string; title: string; state: string; reason: string; reason_zh: string; size: number; passages: number;
}
export interface Passage { number: number; place: Place; heading: string; content: string }
export interface Hit {
  collection: string; collection_name: string; kind: SourceKind; source: string; path: string; title: string;
  place: Place; heading: string; content: string; state: "same" | "changed" | "gone";
}

export const KNOWLEDGE_KEY = "/api/knowledge";
export const KNOWLEDGE_TOPIC = "knowledge";

const at = (id: string, rest = "") => `${KNOWLEDGE_KEY}/${encodeURIComponent(id)}${rest}`;
const send = <T>(url: string, method: string, body?: unknown) =>
  jsonFetch<T>(url, { method, ...(body === undefined ? {} : { body: JSON.stringify(body) }) });

export const readKnowledge = () => jsonFetch<KnowledgeList>(KNOWLEDGE_KEY);

export const createCollection = (fields: { name: string; description?: string; targets?: string[] }) =>
  send<Collection>(KNOWLEDGE_KEY, "POST", fields);
export const changeCollection = (id: string, fields: Partial<Pick<Collection, "name" | "description" | "everywhere" | "projects" | "agents">>) =>
  send<Collection>(at(id), "PATCH", fields);
export const setMember = (id: string, kind: "projects" | "agents", member: string, used: boolean) =>
  send<Collection>(at(id, "/members"), "PUT", { kind, member, used });
export const removeCollection = (id: string) => send<{ removed: RemovedCollection }>(at(id), "DELETE");
export const deleteCollection = (id: string) => send(at(id, "?forever=true"), "DELETE");
export const restoreCollection = (id: string) => send<Collection>(at(id, "/restore"), "POST");
export const addSources = (id: string, targets: string[]) => send<Collection>(at(id, "/sources"), "POST", { targets });
export const removeSource = (id: string, source: string) =>
  send<Collection>(at(id, `/sources/${encodeURIComponent(source)}`), "DELETE");
export const addNote = (id: string, text: string, title = "") => send<Collection & { source: string }>(at(id, "/notes"), "POST", { text, title });
/** `version` names what was read; a change made from an older one is refused with `note_changed`. */
export interface Note { id: string; title: string; text: string; version: string }
export const readNote = (id: string, source: string) =>
  jsonFetch<Note>(at(id, `/notes/${encodeURIComponent(source)}`));
export const changeNote = (id: string, source: string, text: string, title: string, version?: string) =>
  send<Collection>(at(id, `/notes/${encodeURIComponent(source)}`), "PUT", { text, title, version });
export const updateCollection = (id: string) => send<Collection>(at(id, "/update"), "POST");
export const cancelUpdate = (id: string) => send<{ cancelled: boolean }>(at(id, "/update"), "DELETE");
/** A file the browser has no path for: its bytes go into the collection. */
export const addFile = (id: string, file: File) => jsonFetch<Collection>(at(id, `/files?name=${encodeURIComponent(file.name)}`), {
  method: "POST", body: file, headers: { "Content-Type": "application/octet-stream" },
});
export const readDocuments = (id: string, options: { source?: string; problems?: boolean; text?: string; offset?: number }, signal?: AbortSignal) => {
  const query = new URLSearchParams({ offset: String(options.offset ?? 0), text: options.text ?? "", source: options.source ?? "", problems: String(!!options.problems) });
  return jsonFetch<{ total: number; documents: KnowledgeDocument[] }>(at(id, `/documents?${query}`), { signal });
};
export const readPassages = (id: string, document: number, offset = 0) =>
  jsonFetch<{ document: KnowledgeDocument; passages: Passage[] }>(at(id, `/documents/${document}?offset=${offset}`));
export const searchKnowledge = (query: string, collection: string, signal?: AbortSignal) =>
  jsonFetch<{ hits: Hit[] }>(`${KNOWLEDGE_KEY}/search?${new URLSearchParams({ q: query, collection })}`, { signal });

/** What an update does now. */
export function progressText(now: Progress, text: Text): string {
  switch (now.phase) {
    case "queued": return text("Waits for another collection", "正在等待另一个知识库");
    case "waiting":
    case "elsewhere": return text("Being read by another program", "另一个程序正在读取");
    case "listing": return text("Looking for files…", "正在查找文件…");
    case "cleaning": return text("Finishing…", "正在完成…");
    default: return text(
      `Reading ${now.done + 1} of ${now.total}${now.pages ? `, page ${now.page} of ${now.pages}` : ""}`,
      `正在读取 ${now.done + 1} / ${now.total}${now.pages ? `，第 ${now.page} / ${now.pages} 页` : ""}`,
    );
  }
}

export const documentCount = (count: number, text: Text) =>
  text(`${countText(text, count)} ${count === 1 ? "document" : "documents"}`, `${countText(text, count)} 个文档`);

/** Why something was not read, or not completely. */
export const reasonText = ({ reason, reason_zh }: { reason: string; reason_zh: string }, text: Text) =>
  text(reason.charAt(0).toUpperCase() + reason.slice(1), reason_zh);

/** Why a request about a collection was refused, for the codes the Worker sends. */
export function refusalText(error: unknown, text: Text): string {
  const { code, message } = (error ?? {}) as { code?: string; message?: string };
  const words: Record<string, [string, string]> = {
    name_missing: ["Give the collection a name.", "请填写知识库名称。"],
    name_long: ["The name is too long (80 characters at most).", "名称过长（最多 80 个字符）。"],
    name_taken: ["There is already a collection with this name.", "已有同名的知识库。"],
    not_found: ["This collection is no longer there.", "此知识库已不存在。"],
    document_not_found: ["This document is no longer there, or was read again. Open it again.", "此文档已不存在或已重新读取，请重新打开。"],
    conversation_not_found: ["This conversation is not stored yet.", "此对话尚未保存。"],
    branch_not_found: ["This branch is no longer there.", "此分支已不存在。"],
    source_not_found: ["This source is no longer in the collection.", "知识库中已没有此来源。"],
    target_missing: ["Enter a path or a web address.", "请输入路径或网址。"],
    relative: ["Enter the whole path, for example C:\\Docs or /home/me/docs.", "请输入完整路径，例如 C:\\Docs 或 /home/me/docs。"],
    no_such_path: ["There is no file or folder at this path.", "此路径下没有文件或文件夹。"],
    not_a_file: ["This is neither a file nor a folder.", "这既不是文件也不是文件夹。"],
    address: ["This is not a web address that can be added.", "无法添加这个网址。"],
    too_wide: ["The home folder and the root of a drive hold the data of programs. Add the folders you need instead.", "主文件夹和磁盘根目录包含程序数据，请改为添加需要的文件夹。"],
    own_data: ["This folder holds OpenProgram's own data.", "此文件夹包含 OpenProgram 自身的数据。"],
    too_many: ["A collection has at most 1,000 sources. Add a folder instead.", "一个知识库最多 1,000 个来源，请改为添加文件夹。"],
    note_changed: ["The note was changed since you opened it.", "笔记在你打开之后已被修改。"],
    note_empty: ["The note has no text.", "笔记没有内容。"],
    note_long: ["The note is too long (400,000 characters at most). Add it as a file instead.", "笔记过长（最多 400,000 个字符），请改为以文件添加。"],
    too_large: ["The file is larger than 200 MB.", "文件大于 200 MB。"],
    disk_full: ["The disk is full.", "磁盘已满。"],
  };
  const known = code ? words[code] : undefined;
  return known ? text(...known) : message || text("Something went wrong. Try again.", "操作失败，请重试。");
}

export type CollectionChoice = Pick<Collection, "id" | "name" | "description" | "status" | "documents" | "everywhere">;
/** What one conversation uses: its own choice, or null for the collections of its project and Agent (`default`). */
export interface CollectionUse { choice: string[] | null; default: string[]; collections: CollectionChoice[] }
export const readUse = (of: { session: string; branch: string; agent: string; project: string }) =>
  jsonFetch<CollectionUse>(`${KNOWLEDGE_KEY}/use?${new URLSearchParams({ session_id: of.session, branch_id: of.branch, agent_id: of.agent, project_id: of.project })}`);
export const chooseCollections = (session: string, branch: string, choice: string[] | null) =>
  send<{ choice: string[] | null }>(`${KNOWLEDGE_KEY}/use`, "PUT", { session_id: session, branch_id: branch, choice });
