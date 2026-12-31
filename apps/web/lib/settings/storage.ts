/** What /api/storage answers, and the sentences of Settings > Storage and of the notice about a full disk. */
import { STORAGE_URL } from "./settings-urls";
import { countText, type Text } from "@/lib/i18n/format";

export interface Disk {
  free: number;
  total: number;
  /** "low": less than the setting names. "full": no message is sent. */
  level: "ok" | "low" | "full";
}

export interface StorageCategory {
  id: string;
  label: string;
  label_zh: string;
  about: string;
  about_zh: string;
  /** What clearing takes away; empty where nothing is cleared. */
  loses: string;
  loses_zh: string;
  /** Everything cleared is made or downloaded again. */
  lossless: boolean;
  /** The page that manages it. */
  page: string;
  bytes: number;
  /** How much of it clearing frees. */
  clearable: number;
}

/** A copy of the data made before an update rewrote it, or before one of these was restored. */
export interface UpdateCopy {
  name: string;
  kind: "update" | "restore";
  /** Unix seconds. */
  created_at: number;
  /** null until the next measurement. */
  bytes: number | null;
}

export interface Measuring { started_at: number; category?: string; bytes?: number; files?: number }

export interface StorageReply {
  directory: string;
  disk: Disk | null;
  /** Unix seconds; null before the first measurement. */
  measured_at: number | null;
  old: boolean;
  total: number;
  /** Folders that could not be read. */
  unreadable: number;
  categories: StorageCategory[];
  /** Newest first; a Worker that is still to be updated does not say them. */
  update_copies?: UpdateCopy[];
  conversations: number;
  running: Measuring | null;
  failed: { code: string; message: string } | null;
  /** The category that is being cleared now, by any window. */
  clearing: string | null;
}

export interface MeasuredConversation {
  id: string;
  title: string;
  bytes: number;
  /** The part of its attached files. */
  attachments: number;
  /** Unix seconds. */
  updated_at: number;
  archived: boolean;
}

export interface ConversationsReply { rows: MeasuredConversation[]; next: number | null; total: number }

/** How many conversations each click lists. */
const LISTED = 20;
export const conversationsUrl = (offset: number) => `${STORAGE_URL}/conversations?offset=${offset}&limit=${LISTED}`;

export const deleteUpdateCopyUrl = (name: string) => `${STORAGE_URL}/update-copies/${encodeURIComponent(name)}/delete`;

const GB = 1024 ** 3;

/** `512 B`, `34 KB`, `2.5 MB`, `1.2 GB`. */
export function sizeText(bytes: number): string {
  if (bytes < 1024) return `${Math.round(bytes)} B`;
  if (bytes < 1024 ** 2) return `${Math.round(bytes / 1024)} KB`;
  if (bytes < GB) return `${Number((bytes / 1024 ** 2).toFixed(1))} MB`;
  return `${Number((bytes / GB).toFixed(1))} GB`;
}

export function measuringText(running: Measuring | null, text: Text): string {
  if (!running?.files) return text("Measuring…", "正在统计…");
  const files = countText(text, running.files);
  const size = sizeText(running.bytes ?? 0);
  return text(`Measuring: ${files} files, ${size}`, `正在统计：${files} 个文件，${size}`);
}

/** What the free space means; "" while there is enough. */
export function diskWarning(disk: Partial<Disk> | null | undefined, text: Text): string {
  if (disk?.free === undefined) return "";
  const free = sizeText(disk.free);
  if (disk.level === "full") {
    return text(
      `The disk is full (${free} free). No message is sent until some space is free, because nothing more can be saved.`,
      `磁盘已满（剩余 ${free}）。释放空间之前不会发送消息，因为已经无法保存任何内容。`);
  }
  if (disk.level === "low") {
    return text(
      `The disk is almost full (${free} free). When it is full, OpenProgram can no longer save messages.`,
      `磁盘空间即将用完（剩余 ${free}）。空间用完后，OpenProgram 将无法保存消息。`);
  }
  return "";
}

export function clearedText({ freed, left }: { freed: number; left: number }, text: Text): string {
  const stayed = left ? text(` ${left} ${left === 1 ? "part is" : "parts are"} in use and stayed.`, `有 ${left} 项正在使用，未清除。`) : "";
  return text(`Freed ${sizeText(freed)}.`, `已释放 ${sizeText(freed)}。`) + stayed;
}

/** Why there are no new sizes. */
export function measureFailureText({ code, message }: { code: string; message: string }, text: Text): string {
  return code === "interrupted" || code === "crashed" ? storageFailureText(code, message, text)
    : `${text("The sizes were not measured: ", "未能统计大小：")}${message}`;
}

/** Why something was not cleared or measured, by the code of the Worker; `said` is its own sentence. */
export function storageFailureText(code: string | undefined, said: string, text: Text): string {
  switch (code) {
    case "busy": return text("Something is being cleared already. Try again when it has ended.", "正在清除其他内容，请在完成后重试。");
    case "in_use": return text(said, "其中的内容正在使用，请稍后重试。");
    case "interrupted": return text("OpenProgram stopped before the sizes were measured.", "OpenProgram 在统计完成之前停止了。");
    case "crashed": return text("The process that measures ended before it was finished. The log says more.", "统计进程提前结束，详情见日志。");
    default: return said;
  }
}
