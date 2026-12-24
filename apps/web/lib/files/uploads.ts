/**
 * Files on their way into a project folder: dropped on the file tree or
 * chosen there. An upload belongs to its project, not to the tree that
 * started it, so it goes on while another panel or project is shown.
 *
 * The names that are taken are asked for before anything is sent, and the
 * person decides once for all of them. Each file is one request
 * (`POST /api/files/upload`); in a project in WSL or on an SSH host the
 * worker hands its bytes on to that machine as they arrive, so the progress
 * is that of the whole way.
 */
import { create } from "zustand";

import { showToast } from "@/lib/format-utils/toast";
import { HttpError, jsonFetch } from "@/lib/net/fetch-client";
import { sendFile } from "@/lib/net/send-file";
import { freeName } from "./upload-free";

type Text = (en: string, zh: string) => string;

/** A file with its path below the folder it is added to. */
export interface IncomingFile { path: string; file: File }
export interface FailedFile { path: string; reason: string }

export interface Upload {
  id: number;
  projectId: string;
  folder: string;
  phase: "checking" | "sending" | "failed";
  count: number;
  /** Files whose request is over. */
  done: number;
  bytes: number;
  sent: number;
  failed: FailedFile[];
}

/** As the worker's limit (routes/files/upload.py). */
const MAX_BYTES = 1024 ** 3;
/** Names in one question; the worker takes 20,000. */
const NAMES_AT_ONCE = 10_000;
/** Requests at the same time: each is a connection of its own on an SSH host. */
const AT_ONCE = 4;
const SHOW_EVERY_MS = 100;

export const useUploads = create<{ items: Upload[] }>(() => ({ items: [] }));

interface Work { stop: AbortController; retry: IncomingFile[]; text: Text }
const works = new Map<number, Work>();
let lastId = 0;

const under = (folder: string, path: string) => (folder ? `${folder}/${path}` : path);

function change(id: number, fields: Partial<Upload>) {
  useUploads.setState(({ items }) => ({ items: items.map((item) => (item.id === id ? { ...item, ...fields } : item)) }));
}

function remove(id: number) {
  works.delete(id);
  useUploads.setState(({ items }) => ({ items: items.filter((item) => item.id !== id) }));
}

/** Those of the paths that are taken in the project. */
async function taken(projectId: string, paths: string[], signal: AbortSignal): Promise<Set<string>> {
  const found = new Set<string>();
  for (let from = 0; from < paths.length; from += NAMES_AT_ONCE) {
    const reply = await jsonFetch<{ taken: string[] }>("/api/files/upload/check", {
      method: "POST", signal, body: JSON.stringify({ project_id: projectId, paths: paths.slice(from, from + NAMES_AT_ONCE) }),
    });
    for (const path of reply.taken) found.add(path);
  }
  return found;
}

const inFolder = (path: string, name: (last: string) => string) => {
  const cut = path.lastIndexOf("/") + 1;
  return path.slice(0, cut) + name(path.slice(cut));
};

/** A free path for each file whose own is taken: "name 2.ext", "name 3.ext", … */
async function freePaths(projectId: string, clashing: string[], others: Set<string>, signal: AbortSignal): Promise<Map<string, string>> {
  const chosen = new Map<string, string>();
  const used = new Set(others);
  for (let from = 2, left = clashing; left.length && from < 1000; from += 10) {
    const tries = left.map((path) => Array.from({ length: 10 }, (_, step) => inFolder(path, (name) => freeName(name, from + step))));
    const gone = await taken(projectId, tries.flat(), signal);
    left = left.filter((path, index) => {
      const free = tries[index].find((each) => !gone.has(each) && !used.has(each));
      if (free) { chosen.set(path, free); used.add(free); }
      return !free;
    });
  }
  return chosen;
}

function reasonOf(error: unknown, text: Text): string {
  if (error instanceof HttpError) {
    if (error.code === "EXISTS") return text("The name is taken", "名称已被占用");
    if (error.code === "PAYLOAD_TOO_LARGE") return text("Larger than 1 GB", "超过 1 GB");
    if (error.code === "MACHINE_UNREACHABLE") return text(`The machine does not answer: ${error.message}`, `机器没有响应：${error.message}`);
    return error.message;
  }
  return text("The connection to OpenProgram broke off", "与 OpenProgram 的连接中断");
}

/** Nothing more can arrive after one of these. */
const isOver = (error: unknown) => !(error instanceof HttpError) || error.code === "MACHINE_UNREACHABLE";

const canRead = (file: File) => file.slice(0, 1).arrayBuffer().then(() => true, () => false);

/** Adds the files to `folder` of the project; resolves when the upload is over. */
export async function uploadFiles(projectId: string, folder: string, files: IncomingFile[], text: Text): Promise<void> {
  const id = ++lastId;
  const stop = new AbortController();
  works.set(id, { stop, retry: [], text });
  useUploads.setState(({ items }) => ({ items: [...items, {
    id, projectId, folder, phase: "checking", count: files.length, done: 0, bytes: files.reduce((sum, { file }) => sum + file.size, 0), sent: 0, failed: [],
  }] }));

  const failed: FailedFile[] = [];
  const again: IncomingFile[] = [];
  const fail = (item: IncomingFile, reason: string) => { failed.push({ path: item.path, reason }); again.push(item); };
  let added = 0;
  let kept = 0;
  let plan: { item: IncomingFile; path: string; replace: boolean }[] = [];
  try {
    const paths = files.map(({ path }) => under(folder, path));
    const gone = await taken(projectId, paths, stop.signal);
    plan = files.map((item, index) => ({ item, path: paths[index], replace: false }));
    const clashing = paths.filter((path) => gone.has(path));
    if (clashing.length) {
      const names = clashing.slice(0, 5).join(", ") + (clashing.length > 5 ? text(` and ${clashing.length - 5} more`, ` 以及另外 ${clashing.length - 5} 个`) : "");
      const { chooseAction } = await import("@/components/ui/confirm-dialog");
      const choice = await chooseAction({
        title: clashing.length === 1
          ? text("A file with this name is already there", "已有同名文件")
          : text(`${clashing.length} files with these names are already there`, `已有 ${clashing.length} 个同名文件`),
        description: text(`${names}. A replaced file goes to the recoverable trash.`, `${names}。被替换的文件会移入可恢复的回收站。`),
        confirmLabel: text("Keep both", "两者都保留"),
        alternateLabel: text("Replace", "替换"),
        cancelLabel: text("Skip", "跳过"),
      });
      if (choice === "cancel") {
        plan = plan.filter(({ path }) => !gone.has(path));
        kept = clashing.length;
      } else if (choice === "alternate") {
        for (const each of plan) each.replace = gone.has(each.path);
      } else {
        const free = await freePaths(projectId, clashing, new Set(paths), stop.signal);
        for (const each of plan) each.path = free.get(each.path) ?? each.path;
      }
    }
  } catch (error) {
    if (!stop.signal.aborted) for (const item of files) fail(item, reasonOf(error, text));
    plan = [];
  }

  const tooLarge = plan.filter(({ item }) => item.file.size > MAX_BYTES);
  for (const { item } of tooLarge) fail(item, text("Larger than 1 GB", "超过 1 GB"));
  const queue = plan.filter((each) => !tooLarge.includes(each));
  const progress = new Map<string, number>();
  let shownAt = 0;
  let done = 0;
  const show = (now = false) => {
    if (!now && Date.now() - shownAt < SHOW_EVERY_MS) return;
    shownAt = Date.now();
    change(id, { done, sent: [...progress.values()].reduce((sum, bytes) => sum + bytes, 0) });
  };
  change(id, { phase: "sending", count: queue.length, bytes: queue.reduce((sum, { item }) => sum + item.file.size, 0) });

  let over: string | null = null;
  const sender = async () => {
    for (let next = queue.shift(); next && !stop.signal.aborted; next = queue.shift()) {
      const { item, path, replace } = next;
      if (over) { fail(item, over); continue; }
      const query = new URLSearchParams({ project_id: projectId, path, ...(replace ? { replace: "1" } : {}) });
      try {
        await sendFile(`/api/files/upload?${query}`, item.file, stop.signal, (bytes) => { progress.set(path, bytes); show(); });
        added += 1;
        progress.set(path, item.file.size);
      } catch (error) {
        progress.delete(path);
        if (stop.signal.aborted) return;
        // The browser reports a file it cannot read as a broken connection.
        const unread = !(error instanceof HttpError) && !(await canRead(item.file));
        const reason = unread ? text("The file cannot be read", "无法读取此文件") : reasonOf(error, text);
        if (!unread && isOver(error)) over = reason;
        fail(item, reason);
      }
      done += 1;
      show(done === 1 || !queue.length);
    }
  };
  await Promise.all(Array.from({ length: AT_ONCE }, sender));

  window.dispatchEvent(new CustomEvent("project-files-changed", { detail: { project_id: projectId } }));
  const where = folder || text("the project root", "项目根目录");
  if (stop.signal.aborted) {
    showToast(text(`Stopped. ${added} of ${files.length} files were added to ${where}.`, `已停止。${files.length} 个文件中已有 ${added} 个添加到 ${where}。`));
  } else if (added) {
    showToast(text(`Added ${added} file${added === 1 ? "" : "s"} to ${where}`, `已添加 ${added} 个文件到 ${where}`));
  }
  if (kept) showToast(text(`${kept} already existed and ${kept === 1 ? "was" : "were"} left unchanged`, `${kept} 个同名文件已存在，未更改`), { duration: 5000 });
  const work = works.get(id);
  if (!failed.length || stop.signal.aborted || !work) return remove(id);
  work.retry = again;
  change(id, { phase: "failed", failed });
}

/** Ends an upload. What has arrived stays; the file on its way leaves nothing. */
export function cancelUpload(id: number) {
  works.get(id)?.stop.abort();
}

export function dismissUpload(id: number) {
  remove(id);
}

/** Sends the files that failed once more. */
export function retryUpload(id: number) {
  const item = useUploads.getState().items.find((each) => each.id === id);
  const work = works.get(id);
  if (!item || !work) return;
  remove(id);
  void uploadFiles(item.projectId, item.folder, work.retry, work.text);
}
