/** The previews of a conversation's web project: the commands that serve it
 *  and the ones running (openprogram/host/web_preview.py). */
import { HttpError, jsonFetch } from "../net/fetch-client";
import { desktopBridge } from "../desktop/bridge/bridge-api";
import { useSessionStore } from "../session-store";
import { isDraftSession, useCenterTabs } from "../tabs/center-tabs-store";

/** A command that serves the project. */
export type FoundPreview = {
  name: string;
  command: string;
  folder: string;
  port: number | null;
  /** The command that installs what is missing first, or "". */
  install: string;
  /** The file that lists what is installed, such as `package.json`. */
  install_from?: string;
  source: string;
};

export type WebPreview = {
  /** The managed process that serves it. */
  id: string;
  name: string;
  command: string;
  folder: string;
  url: string;
  status: "starting" | "ready" | "failed" | "stopped";
  exit_code: number | null;
  last_line: string;
  /** Its process installs what is missing before it serves. */
  installs?: boolean;
};

const base = (sessionId: string) => `/api/session/${encodeURIComponent(sessionId)}/web-preview`;

/** `projectId`: the project picked for a chat that was not sent yet; a conversation knows its own. */
export const readWebPreviews = (sessionId: string, find: boolean, projectId?: string | null) =>
  jsonFetch<{ previews: WebPreview[]; found?: FoundPreview[] }>(
    `${base(sessionId)}?find=${find}${projectId ? `&project_id=${encodeURIComponent(projectId)}` : ""}`, { cache: "no-store" });

export const startWebPreview = (sessionId: string, name: string, options: { projectId?: string | null; install?: boolean } = {}) =>
  jsonFetch<{ preview: WebPreview }>(base(sessionId), { method: "POST", body: JSON.stringify({
    name, ...(options.projectId ? { project_id: options.projectId } : {}), ...(options.install ? { install: true } : {}),
  }) });

/** Why a preview did not start or stop, in the language of the interface. */
export function previewErrorText(failure: unknown, text: (en: string, zh: string) => string): string {
  const message = failure instanceof Error ? failure.message : String(failure);
  if (!(failure instanceof HttpError)) return message;
  let detail = "";
  try { detail = String((JSON.parse(failure.body ?? "") as { detail?: unknown }).detail ?? ""); } catch { /* no reason came with it */ }
  switch (failure.code ?? message) {
    case "other_machine": return text(message, "预览在这台电脑上运行，而这个对话的命令在另一台机器上运行。");
    case "folder_missing": return text(message, `文件夹 ${detail} 不存在。`);
    case "port_taken": return text(message, `端口 ${detail} 已被其他程序占用，而这个配置不允许使用其他端口。`);
    case "command_failed": return text(message, `命令无法启动：${detail}`);
    case "not_found": return text("This command is no longer in the project.", "项目中已没有这条命令。");
    case "forbidden": return text("Only the owner of this computer can start a preview.", "只有这台电脑的所有者可以启动预览。");
    case "process_unavailable": return text("The running programs could not be read. Try again.", "无法读取正在运行的程序，请重试。");
    default: return message;
  }
}

/** How long a sent message may take to become a conversation, before its chat counts as discarded. */
const SETTLE_MS = 5000;
const followed = new Set<string>();
/** Kept for this window's next load: a reload keeps its unsent chats and their previews.
 *  Another window has none of these chats and must not take them for closed. */
const FOLLOWED_KEY = "op.previewDrafts";

function keepFollowed(): void {
  try {
    if (followed.size) sessionStorage.setItem(FOLLOWED_KEY, JSON.stringify([...followed]));
    else sessionStorage.removeItem(FOLLOWED_KEY);
  } catch { /* without storage they are followed until the page is loaded again */ }
}

/** Previews started in a chat that was not sent yet stay with the conversation
 *  once it is; when its tab is closed instead, they stop. `left`: the chat is
 *  not shown any more, so its tab may be closed already. */
export function stopWithDraft(chatKey: string, left = false): void {
  if (followed.has(chatKey)) return;
  followed.add(chatKey);
  keepFollowed();
  let unsubscribe = () => {};
  const look = () => {
    if (isDraftSession(chatKey)) return;
    unsubscribe();
    setTimeout(() => {
      followed.delete(chatKey);
      // The tabs of a page that was just loaded come after its first change.
      if (isDraftSession(chatKey)) { stopWithDraft(chatKey); return; }
      keepFollowed();
      if (useSessionStore.getState().conversations[chatKey]) return;
      // The Worker leaves a chat that was sent alone.
      void jsonFetch(`${base(chatKey)}?unsent=true`, { method: "DELETE" }).catch(() => undefined);
    }, SETTLE_MS);
  };
  if (left && !isDraftSession(chatKey)) look();
  else unsubscribe = useCenterTabs.subscribe(look);
}

/** Follow the unsent chats of the page before it was loaded again. */
export function followKeptDrafts(): void {
  try {
    const kept: unknown = JSON.parse(sessionStorage.getItem(FOLLOWED_KEY) ?? "[]");
    if (Array.isArray(kept)) for (const key of kept) if (typeof key === "string") stopWithDraft(key);
  } catch { /* none was kept */ }
}

/** Whether this window can show an address of the computer the Worker runs on. */
export const reachesPreviews = () =>
  Boolean(desktopBridge()) || (typeof location !== "undefined" && /^(localhost|127\.0\.0\.1|\[::1\])$/.test(location.hostname));

/** Show the page beside its chat in the App's browser, or in a new tab of this browser. */
export function openWebPreview(sessionId: string, preview: Pick<WebPreview, "url" | "name">): void {
  if (!desktopBridge()) {
    window.open(preview.url, "_blank", "noopener,noreferrer");
    return;
  }
  const tabs = useCenterTabs.getState();
  if (!tabs.openPagePreview(sessionId, { url: preview.url, title: preview.name })) tabs.openWebTab(preview.url);
}
