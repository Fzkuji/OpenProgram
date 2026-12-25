/** The requests about a research, and what is said of it. Which research each
 *  conversation has is in session-research.ts. */
import { jsonFetch } from "@/lib/net/fetch-client";
import { formatElapsed } from "@/lib/format-utils/elapsed";
import { writeLocal } from "@/lib/storage/local-storage";
import { noteResearch, updateSessionResearch, useResearch, type Research, type ResearchSource } from "./session-research";

export * from "./session-research";

type Text = (en: string, zh: string) => string;

export interface ResearchReport {
  version: number;
  title: string;
  language: string;
  created_at: number;
  html: string;
  about: string;
  headings: { level: number; text: string; id: string }[];
  cited: ResearchSource[];
  others: ResearchSource[];
  statements: number;
  unsourced_count: number;
  own_count: number;
  figures_count: number;
}
export interface ResearchDetail {
  research: Research & { sources: ResearchSource[]; searches: { query: string; found: number; at: number }[] };
  report: ResearchReport | null;
}

const base = (sessionId: string) => `/api/sessions/${encodeURIComponent(sessionId)}/research`;

export const readResearchList = (sessionId: string, signal?: AbortSignal) =>
  jsonFetch<{ items: Research[] }>(base(sessionId), { signal });

export const readResearch = (sessionId: string, id: string, version?: number, signal?: AbortSignal) =>
  jsonFetch<ResearchDetail>(`${base(sessionId)}/${id}${version ? `?version=${version}` : ""}`, { signal });

export const readSourceText = (sessionId: string, id: string, n: number) =>
  jsonFetch<{ text: string }>(`${base(sessionId)}/${id}/sources/${n}`);

/** Change a research and take the answer into the store. A refusal is thrown with its reason in the interface's language. */
export async function changeResearch(sessionId: string, id: string, body: Record<string, unknown>, text: Text): Promise<void> {
  let answer: { research?: Research; deleted?: string };
  try {
    answer = await jsonFetch(`${base(sessionId)}/${id}`, { method: "POST", body: JSON.stringify(body) });
  } catch (error) {
    throw new Error(refusalText(error, text));
  }
  if (answer.research) noteResearch(sessionId, answer.research);
  else if (answer.deleted && useResearch.getState().bySession[sessionId]?.id === id) updateSessionResearch(sessionId, null);
}

export function refusalText(error: unknown, text: Text): string {
  const body = (error as { body?: string })?.body;
  try {
    const said = JSON.parse(body ?? "") as { error?: string; error_zh?: string };
    if (said.error) return text(said.error, said.error_zh || said.error);
  } catch { /* no JSON: the error's own message */ }
  return error instanceof Error ? error.message : String(error);
}

export const EXPORT_FORMATS = ["docx", "pdf", "md", "html"] as const;
export type ExportFormat = (typeof EXPORT_FORMATS)[number];

/** Save the report as a file. A PDF without a browser to print it is a refusal with a code. */
export async function downloadReport(sessionId: string, id: string, version: number, format: ExportFormat): Promise<void> {
  const reply = await fetch(`${base(sessionId)}/${id}/export?format=${format}&version=${version}`);
  if (!reply.ok) {
    const body = await reply.text();
    throw Object.assign(new Error(`HTTP ${reply.status}`), { body });
  }
  const named = /filename\*=UTF-8''([^;]+)/.exec(reply.headers.get("Content-Disposition") ?? "");
  const url = URL.createObjectURL(await reply.blob());
  const link = document.createElement("a");
  link.href = url;
  link.download = named ? decodeURIComponent(named[1]) : `research.${format}`;
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 60_000);
}

/** Seconds turns have worked on it, with the present one counted up to `now` (milliseconds). */
export function workedSeconds(research: Research, now: number): number {
  const since = research.active_since;
  return research.spent.seconds + (since ? Math.max(0, now / 1000 - since) : 0);
}

const STOPPED: Record<string, [string, string]> = {
  person: ["You stopped it.", "你停止了它。"],
  failed: ["The reply failed.", "回复失败。"],
  restart: ["OpenProgram ended meanwhile.", "OpenProgram 中途退出。"],
  limit: ["A limit was reached.", "达到上限。"],
  no_plan: ["Answer the agent in the conversation to go on.", "在对话中回答 Agent 即可继续。"],
  no_report: ["The reply ended without a report.", "回复结束时没有写出报告。"],
  not_started: ["Its message was not sent.", "消息没有发出。"],
};
const FINISHED: Record<string, [string, string]> = {
  minutes: ["The time limit was reached.", "达到时间上限。"],
  cost_usd: ["The cost limit was reached.", "达到费用上限。"],
  sources: ["The limit of sources was reached.", "达到来源数量上限。"],
};
const MISSING: Record<string, [string, string]> = {
  search: ["This Agent has no web search: it works from addresses and files you name.", "此 Agent 没有网页搜索：只能根据你给出的网址和文件研究。"],
  read: ["This Agent cannot open web pages: only what the search cites counts as a source.", "此 Agent 不能打开网页：只有搜索引用的内容算作来源。"],
  both: ["This Agent has neither web search nor web fetch. Switch on Web Search in the menu, or choose another Agent.", "此 Agent 既没有网页搜索也没有网页读取。请在菜单中打开“网页搜索”，或选择其他 Agent。"],
};

export function statusText(research: Research, text: Text): string {
  switch (research.status) {
    case "planning": return text("Planning the research", "正在制定研究计划");
    case "planned": return text("Research plan", "研究计划");
    case "researching": return text("Researching", "正在研究");
    case "writing": return text("Writing the report", "正在写报告");
    case "done": return text("Research report", "研究报告");
    case "stopped": return research.reason === "no_plan" ? text("Research: the agent asks", "研究：Agent 有问题") : text("Research stopped", "研究已停止");
    default: return text("Research ended", "研究已结束");
  }
}

/** Why it stands where it stands, and what it lacks; empty when there is nothing to say. */
export function reasonText(research: Research, text: Text): string {
  const parts: ([string, string] | undefined)[] = [
    research.status === "stopped" ? STOPPED[research.reason] : research.status === "writing" ? FINISHED[research.finish] : undefined,
    ["planning", "planned", "researching"].includes(research.status) ? MISSING[research.missing ?? ""] : undefined,
  ];
  return parts.filter((part) => part !== undefined).map((part) => text(...part)).join(" ");
}

/** What the agent does at the moment: the query, or the host of the page. */
export function activityText(research: Research, text: Text): string {
  const activity = research.activity;
  if (!activity?.text) return "";
  if (activity.kind === "search") return text(`Searching: ${activity.text}`, `搜索：${activity.text}`);
  let shown = activity.text;
  try { shown = new URL(activity.text).host.replace(/^www\./, ""); } catch { shown = activity.text.split(/[\\/]/).pop() || activity.text; }
  return text(`Reading ${shown}`, `阅读 ${shown}`);
}

/** Searches, sources, time and cost, each against its limit. */
export function progressParts(research: Research, now: number, text: Text): string[] {
  const { limits, spent } = research;
  const time = formatElapsed(workedSeconds(research, now), text);
  const cost = `${spent.cost_known ? "" : "≥ "}$${spent.cost_usd.toFixed(2)}`;
  return [
    text(`${research.search_count} searches`, `${research.search_count} 次搜索`),
    limits.sources ? text(`${research.source_count} of ${limits.sources} sources`, `来源 ${research.source_count}/${limits.sources}`)
      : text(`${research.source_count} sources`, `${research.source_count} 个来源`),
    limits.minutes ? text(`${time} of ${limits.minutes} min`, `${time}，上限 ${limits.minutes} 分钟`) : time,
    limits.cost_usd ? text(`${cost} of $${limits.cost_usd}`, `${cost}，上限 $${limits.cost_usd}`) : cost,
  ];
}

const DISMISSED = "openprogram.research.dismissed";
const MAX_DISMISSED = 100;
/** The reports whose line above the input box was closed, the newest last. */
function dismissed(): string[] {
  try { return JSON.parse(localStorage.getItem(DISMISSED) ?? "[]") as string[]; } catch { return []; }
}
const versionOf = (research: Research) => `${research.id}/${research.report?.version ?? 0}`;
export const isDismissed = (research: Research): boolean => dismissed().includes(versionOf(research));
export function dismiss(research: Research): void {
  const kept = [...dismissed().filter((one) => one !== versionOf(research)), versionOf(research)].slice(-MAX_DISMISSED);
  writeLocal(DISMISSED, JSON.stringify(kept)); // Not stored, the line is shown again.
}
