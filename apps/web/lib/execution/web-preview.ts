/** The previews of a conversation's web project: the commands that serve it
 *  and the ones running (openprogram/host/web_preview.py). */
import { jsonFetch } from "../net/fetch-client";
import { desktopBridge } from "../desktop/bridge/bridge-api";
import { useCenterTabs } from "../tabs/center-tabs-store";

/** A command that serves the project. */
export type FoundPreview = {
  name: string;
  command: string;
  folder: string;
  port: number | null;
  /** The command that installs what is missing first, or "". */
  install: string;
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
};

const base = (sessionId: string) => `/api/session/${encodeURIComponent(sessionId)}/web-preview`;

export const readWebPreviews = (sessionId: string, find: boolean) =>
  jsonFetch<{ previews: WebPreview[]; found?: FoundPreview[] }>(`${base(sessionId)}?find=${find}`, { cache: "no-store" });

export const startWebPreview = (sessionId: string, name: string) =>
  jsonFetch<{ preview: WebPreview }>(base(sessionId), { method: "POST", body: JSON.stringify({ name }) });

/** Whether this window can show an address of the computer the Worker runs on. */
export const reachesPreviews = () =>
  Boolean(desktopBridge()) || (typeof location !== "undefined" && /^(localhost|127\.0\.0\.1|\[::1\])$/.test(location.hostname));

/** Show the page beside its chat in the App's browser, or in a new tab of this browser. */
export function openWebPreview(sessionId: string, preview: WebPreview): void {
  if (!desktopBridge()) {
    window.open(preview.url, "_blank", "noopener,noreferrer");
    return;
  }
  const tabs = useCenterTabs.getState();
  if (!tabs.openPagePreview(sessionId, { url: preview.url, title: preview.name })) tabs.openWebTab(preview.url);
}
