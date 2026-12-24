/** The knowledge collections as the Worker answers them
 *  (openprogram/interfaces/server/routes/catalog/knowledge.py), and the words for their states. */
import { jsonFetch } from "@/lib/net/fetch-client";
import type { Place } from "@/lib/files/file-place";

export type Text = (en: string, zh: string) => string;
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
  error: { code: string; message: string } | null;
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
  id: number; source: string; path: string; title: string; state: string; reason: string; size: number; passages: number;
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
  text(`${count.toLocaleString("en")} ${count === 1 ? "document" : "documents"}`, `${count.toLocaleString("en")} 个文档`);

/** Why pictures give no text (openprogram/programs/tools/knowledge/collections/pictures.py). */
function recognizer(reason: string): string {
  if (reason.startsWith("Windows has no")) return "Windows 没有其语言的文字识别组件，请在 Windows 设置中添加带文字识别的语言";
  if (reason.startsWith("the text recognition of macOS")) return "无法使用 macOS 的文字识别";
  if (reason.startsWith("text recognition needs tesseract")) return "文字识别需要 tesseract，此电脑没有安装";
  if (reason.startsWith("they are stored")) return "图片的存储格式无法解码";
  const most = /^the text of (\d+) (pages|pictures)/.exec(reason);
  return most ? `最多识别 ${most[1]} ${most[2] === "pages" ? "页" : "张图片"}的文字` : reason;
}

/** Reasons the Worker gives in English, in the person's language. An unknown one stays as it is. */
export function reasonText(reason: string, text: Text): string {
  const known: [RegExp, (found: RegExpExecArray) => string][] = [
    [/^the (file|folder) is not there; it was moved or deleted, or its drive is not connected$/, (f) => `找不到此${f[1] === "file" ? "文件" : "文件夹"}：它已被移动或删除，或所在的磁盘没有连接`],
    [/^the system refuses to open (it|the file|the folder)$/, () => "系统拒绝打开"],
    [/^it holds no text$/, () => "没有文字内容"],
    [/^only its first (\d+) passages are searched$/, (f) => `只搜索前 ${f[1]} 个段落`],
    [/^the folder is empty; its drive may not be connected\. Update takes its documents out$/, () => "文件夹是空的，所在的磁盘可能没有连接。点击“更新”会移除其中的文档"],
    [/^(\d+) of its (\d+) pages are pictures without text: (.*)$/, (f) => `${f[2]} 页中有 ${f[1]} 页是没有文字的图片：${recognizer(f[3]!)}`],
    [/^the text in (\d+) of its (\d+) pictures is not searched: (.*)$/, (f) => `${f[2]} 张图片中有 ${f[1]} 张的文字不会被搜索：${recognizer(f[3]!)}`],
    [/^it is a picture: (.*)$/, (f) => `这是图片：${recognizer(f[1]!)}`],
    [/^it is no picture, or it is damaged$/, () => "不是图片，或文件已损坏"],
    [/^it is not an Office file, or it is damaged$/, () => "不是 Office 文件，或文件已损坏"],
    [/^its XML is damaged/, () => "文件内部的 XML 已损坏"],
    [/^it is larger than (\d+) MiB$/, (f) => `大于 ${f[1]} MiB`],
    [/^its part .* is larger than (\d+) MiB$/, (f) => `文件内有一部分大于 ${f[1]} MiB`],
    [/^it (is a ZIP archive without|has no) (a )?(document|presentation|workbook)/, () => "文件中没有文档、演示文稿或工作簿内容"],
    [/^it has no sheet with cells$/, () => "工作簿中没有包含单元格的工作表"],
    [/^it has ([\d,]+) files; the first ([\d,]+) are read$/, (f) => `共有 ${f[1]} 个文件，只读取前 ${f[2]} 个`],
    [/^it is larger than (\d+) MB$/, (f) => `大于 ${f[1]} MB`],
    [/^it is a text larger than (\d+) MB$/, (f) => `文本大于 ${f[1]} MB`],
    [/^it is not a kind of file whose text can be read$/, () => "无法读取此类文件的文字"],
    [/^it is not a PDF file, or it is damaged/, () => "不是 PDF 文件，或文件已损坏"],
    [/^its content is in the cloud only; /, () => "内容只在云端：请先打开一次，或将文件夹保留在此电脑上"],
    [/^reading it ended the reader twice: /, () => "读取它两次导致读取进程结束：文件已损坏，或需要超过 2 GB 内存"],
    [/^the server does not answer in time$/, () => "服务器没有及时响应"],
    [/^the server answers (.+)$/, (f) => `服务器返回 ${f[1]}`],
    [/^the server cannot be reached/, () => "无法连接服务器"],
    [/^the page holds no text/, () => "网页没有文字内容，可能由浏览器中的脚本生成"],
    [/^the address may not be fetched/, () => "不允许访问此地址"],
    [/password/i, () => "文件有密码保护"],
    [/LibreOffice/, () => "此格式需要电脑上装有 LibreOffice 或 Microsoft Office 才能读取"],
    [/^it is not an EPUB book, or it is damaged$/, () => "不是 EPUB 电子书，或文件已损坏"],
    [/^it is a PDF larger than 5 MB; /, () => "网上的 PDF 大于 5 MB：请下载后以文件添加"],
    [/^it is no page with text \((.*)\)$/, (f) => `不是含文字的网页（${f[1]}）`],
    [/^it was deleted while the collection was updated$/, () => "更新期间文件被删除"],
    [/^it cannot be read \((.*)\)$/, (f) => `无法读取（${f[1]}）`],
    [/^the (file|folder) cannot be reached \((.*)\)$/, (f) => `无法访问此${f[1] === "file" ? "文件" : "文件夹"}（${f[2]}）`],
  ];
  if (text("en", "zh") === "en") return reason ? reason[0].toUpperCase() + reason.slice(1) : reason;
  for (const [pattern, words] of known) {
    const found = pattern.exec(reason);
    if (found) return words(found);
  }
  return reason;
}

/** Why a request about a collection was refused, for the codes the Worker sends. */
export function refusalText(error: unknown, text: Text): string {
  const { code, message } = (error ?? {}) as { code?: string; message?: string };
  const words: Record<string, [string, string]> = {
    name_missing: ["Give the collection a name.", "请填写知识库名称。"],
    name_long: ["The name is too long (80 characters at most).", "名称过长（最多 80 个字符）。"],
    name_taken: ["There is already a collection with this name.", "已有同名的知识库。"],
    not_found: ["This collection is no longer there.", "此知识库已不存在。"],
    document_not_found: ["This document is no longer there, or was read again. Open it again.", "此文档已不存在或已重新读取，请重新打开。"],
    conversation_not_found: ["This conversation is not stored yet.", "此会话尚未保存。"],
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
