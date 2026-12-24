/**
 * Links that open a copy of a conversation or of a page, which this computer
 * serves (`/api/shares`, routes/files/shares.py): what they look like, the calls
 * that change them, the sentences about them, and which dialog is open.
 */
import { create } from "zustand";

import { HttpError, jsonFetch } from "../net/fetch-client.ts";
import { setCachedSettings } from "../prefs/settings-cache.ts";

export const SHARES_URL = "/api/shares";

export type Way = "lan" | "tailnet";
type Text = (en: string, zh: string) => string;

export interface SharedLink {
  id: string;
  kind: "conversation" | "page";
  title: string;
  session_id: string;
  path: string;
  chosen: { head_id?: string; files?: boolean; tools?: boolean; thinking?: boolean; folder?: boolean };
  ways: Way[];
  /** An address for each way, or "" while this computer is not on that network. */
  links: { way: Way; url: string }[];
  created_at: number;
  copied_at: number;
  expires_at: number | null;
  password: boolean;
  messages: number;
  files: number;
  names: string[];
  size: number;
  secrets_removed: number;
  left_out: number;
  missing: string[];
  views: number;
  last_viewed_at: number | null;
}

export interface Reach {
  lan: boolean;
  tailnet: boolean;
  tailnet_outdated: boolean;
  problem: string;
  /** Windows Firewall keeps other devices from the port of the links, and the command that lets them through. */
  warning: string;
  firewall_command?: string;
}

export interface SharesReply { shares: SharedLink[]; reach: Reach }
export interface ShareReply { share: SharedLink; reach: Reach }

export type NewShare =
  & { ways: Way[]; hours: number | null; password: string }
  & ({ kind: "conversation"; session_id: string; head_id: string; files: boolean; tools: boolean; thinking: boolean; language: string }
    | { kind: "page"; path: string; session_id?: string; project_id?: string; folder: boolean });

/** What a dialog is about: a conversation, up to one message or whole, or an HTML file. */
export type ShareTarget =
  | { kind: "conversation"; sessionId: string; messageId?: string }
  | { kind: "page"; path: string; sessionId?: string; projectId?: string };

export const useShareDialog = create<{ target: ShareTarget | null }>(() => ({ target: null }));
export const openShareDialog = (target: ShareTarget): void => useShareDialog.setState({ target });
export const closeShareDialog = (): void => useShareDialog.setState({ target: null });

/** Keep what a call answered where Settings reads the list. */
function kept(reply: ShareReply): ShareReply {
  setCachedSettings<SharesReply>(SHARES_URL, (held) => held && {
    reach: reply.reach,
    shares: held.shares.some((one) => one.id === reply.share.id)
      ? held.shares.map((one) => (one.id === reply.share.id ? reply.share : one)) : [reply.share, ...held.shares],
  });
  return reply;
}

const one = (path: string, method: string, body?: unknown): Promise<ShareReply> =>
  jsonFetch<ShareReply>(`${SHARES_URL}${path}`, { method, body: JSON.stringify(body ?? {}) }).then(kept);

export const makeShare = (body: NewShare): Promise<ShareReply> => one("", "POST", body);
export const updateShare = (id: string): Promise<ShareReply> => one(`/${id}/update`, "POST");
export const changeShare = (id: string, body: { ways?: Way[]; hours?: number | null; password?: string }): Promise<ShareReply> => one(`/${id}`, "PATCH", body);
export async function endShare(id?: string): Promise<void> {
  setCachedSettings<SharesReply>(SHARES_URL, await jsonFetch<SharesReply>(id ? `${SHARES_URL}/${id}` : SHARES_URL, { method: "DELETE" }));
}

/** How long a link can last, in hours; `null` is until its owner ends it. */
export const LASTING: { value: string; hours: number | null }[] = [
  { value: "1", hours: 1 }, { value: "24", hours: 24 }, { value: "168", hours: 168 }, { value: "720", hours: 720 }, { value: "always", hours: null },
];

export function lastingText(hours: number | null, text: Text): string {
  switch (hours) {
    case 1: return text("1 hour", "1 小时");
    case 24: return text("1 day", "1 天");
    case 168: return text("7 days", "7 天");
    case 720: return text("30 days", "30 天");
    default: return text("Until I end it", "直到我手动结束");
  }
}

export const wayText = (way: Way, text: Text): string =>
  (way === "lan" ? text("This network", "当前网络") : text("My tailnet", "我的 Tailscale 网络"));

/** Why a link was not made or changed. The Worker's own sentence stands for a reason not listed here. */
export function shareProblem(error: unknown, text: Text): string {
  const code = error instanceof HttpError ? error.code : undefined;
  switch (code) {
    case "no_conversation": return text("This conversation is on another computer. Share it from the OpenProgram there.", "这个会话在另一台电脑上，请在那台电脑的 OpenProgram 中分享。");
    case "other_computer": return text("This page is on another computer. Share it from the OpenProgram there.", "这个页面在另一台电脑上，请在那台电脑的 OpenProgram 中分享。");
    case "private": return text("A private chat is not shared.", "私密对话不能分享。");
    case "no_message": return text("That message is not in the conversation any more.", "这条消息已不在会话中。");
    case "empty": return text("This conversation has no messages to share yet.", "这个会话还没有可以分享的消息。");
    case "no_page": return text("The page is not there any more.", "这个页面已不存在。");
    case "not_a_page": return text("Only an HTML page can be shared by a link.", "只有 HTML 页面可以用链接分享。");
    case "not_shareable": return text("A hidden file, or one whose name marks a secret, is not shared.", "隐藏文件或名称表明含有凭据的文件不能分享。");
    case "too_large": return text("This page has too many or too large files. Share a folder with only what it needs.", "这个页面的文件过多或过大，请只保留页面需要的文件后再分享。");
    case "no_network": return text("This computer is not on a network the link could be opened from.", "这台电脑当前没有连接可以打开链接的网络。");
    case "short_password": return text("The password needs at least 4 characters.", "密码至少需要 4 个字符。");
    case "long_password": return text("The password can have at most 200 characters.", "密码最多 200 个字符。");
    case "not_found": return text("The link has ended.", "链接已结束。");
    default: return error instanceof Error ? error.message : String(error);
  }
}

/** What the owner should know of a copy: what is in it, what was removed and what is not there. */
export function copyNotes(share: SharedLink, text: Text): string[] {
  const notes: string[] = [];
  if (share.files && share.names.length) {
    const named = share.names.slice(0, 5).join(", ") + (share.files > 5 ? " …" : "");
    notes.push(text(`${share.files} ${share.files === 1 ? "file is" : "files are"} in the copy: ${named}`, `副本中有 ${share.files} 个文件：${named}`));
  }
  if (share.secrets_removed) {
    notes.push(text(
      `${share.secrets_removed} ${share.secrets_removed === 1 ? "value that looks like a secret was" : "values that look like secrets were"} removed from the copy.`,
      `已从副本中移除 ${share.secrets_removed} 处疑似凭据的内容。`));
  }
  if (share.left_out) {
    notes.push(text(
      `${share.left_out} ${share.left_out === 1 ? "file was" : "files were"} left out: too large, hidden or named like a secret.`,
      `有 ${share.left_out} 个文件未包含在内：文件过大、已隐藏，或名称表明含有凭据。`));
  }
  if (share.missing.length) {
    const named = share.missing.slice(0, 3).join(", ") + (share.missing.length > 3 ? " …" : "");
    notes.push(text(`The page names files the project does not have: ${named}.`, `页面引用了项目中不存在的文件：${named}。`));
  }
  return notes;
}

export const ONLY_WHILE_ON = {
  en: "The link opens only while this computer is on and OpenProgram runs. Nothing is put on the internet.",
  zh: "只有这台电脑开机且 OpenProgram 正在运行时，链接才能打开。内容不会发布到互联网。",
};
