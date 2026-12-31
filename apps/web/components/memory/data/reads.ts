/**
 * The Memory page's four reads, kept across visits (keyed by address, so
 * each project's memory is kept apart) and started ahead of the page.
 */
import { prefetchKept } from "@/lib/abilities/kept-read";
import type { CoreBlockInfo, RecentEvent, TimelineDay, TopicPage } from "./types";

export interface CoreState {
  injected: string;
  meta: {
    size: number;
    mtime: number;
    renderedSize: number;
    renderedMtime: number;
    renderedTokens: number;
    injectedTokens: number;
    coreInjectedTokens: number;
    masterTokens: number;
    masterRawTokens: number;
    injectionEnabled: boolean;
    budgetTokens: number;
    droppedBlocks: string[];
    pinnedBlocks: string[];
    coreBlocks: CoreBlockInfo[];
    mapBytes: number;
    mapBudgetBytes: number;
    mapTruncated: boolean;
    droppedSections: string[];
  };
}

/** What `/api/memory/core` answers; every field may be missing. */
interface CoreReply {
  injected_content?: unknown;
  size?: number;
  mtime?: number;
  rendered_size?: number;
  rendered_mtime?: number;
  rendered_tokens?: number;
  injected_tokens?: number;
  core_injected_tokens?: number;
  master_tokens?: number;
  master_raw_tokens?: number;
  injection_enabled?: boolean;
  budget_tokens?: number;
  dropped_blocks?: unknown;
  pinned_blocks?: unknown;
  core_blocks?: unknown;
  map_bytes?: number;
  map_budget_bytes?: number;
  map_truncated?: boolean;
  dropped_sections?: unknown;
}

async function readJson(url: string): Promise<{ data: unknown; response: Response }> {
  const response = await fetch(url);
  if (!response.ok) throw new Error(`${url}: HTTP ${response.status}`);
  return { data: await response.json(), response };
}

export async function readTopics(url: string): Promise<TopicPage[]> {
  const { data } = await readJson(url);
  return Array.isArray(data) ? data as TopicPage[] : [];
}

export async function readTimeline(url: string): Promise<TimelineDay[]> {
  const { data } = await readJson(url);
  return Array.isArray(data) ? data as TimelineDay[] : [];
}

export async function readRecent(url: string): Promise<{ events: RecentEvent[]; limit: number | null }> {
  const { data, response } = await readJson(url);
  const limit = Number(response.headers.get("X-Memory-Recent-Limit"));
  return {
    events: Array.isArray(data) ? data as RecentEvent[] : [],
    limit: Number.isInteger(limit) && limit > 0 ? limit : null,
  };
}

export async function readCore(url: string): Promise<CoreState> {
  const { data } = await readJson(url);
  const d = (data ?? {}) as CoreReply;
  return {
    injected: typeof d.injected_content === "string" ? d.injected_content : "",
    meta: {
      size: d.size ?? 0,
      mtime: d.mtime ?? 0,
      renderedSize: d.rendered_size ?? 0,
      renderedMtime: d.rendered_mtime ?? 0,
      renderedTokens: d.rendered_tokens ?? 0,
      injectedTokens: d.injected_tokens ?? 0,
      coreInjectedTokens: d.core_injected_tokens ?? d.injected_tokens ?? 0,
      masterTokens: d.master_tokens ?? 0,
      masterRawTokens: d.master_raw_tokens ?? 0,
      injectionEnabled: d.injection_enabled ?? true,
      budgetTokens: d.budget_tokens ?? 2000,
      droppedBlocks: Array.isArray(d.dropped_blocks) ? d.dropped_blocks.filter((x): x is string => typeof x === "string") : [],
      pinnedBlocks: Array.isArray(d.pinned_blocks) ? d.pinned_blocks.filter((x): x is string => typeof x === "string") : [],
      coreBlocks: Array.isArray(d.core_blocks) ? d.core_blocks as CoreBlockInfo[] : [],
      mapBytes: d.map_bytes ?? 0,
      mapBudgetBytes: d.map_budget_bytes ?? 6000,
      mapTruncated: d.map_truncated === true,
      droppedSections: Array.isArray(d.dropped_sections) ? d.dropped_sections.filter((x): x is string => typeof x === "string") : [],
    },
  };
}

/** One timeline day's record. */
export async function readTimelineDay(url: string): Promise<string> {
  const { data } = await readJson(url);
  const content = (data as { content?: unknown } | null)?.content;
  return typeof content === "string" ? content : "";
}

/** The personal memory's four reads, side by side (hover, idle). */
export async function prefetchMemory(): Promise<void> {
  await Promise.all([
    prefetchKept("/api/memory/topics", () => readTopics("/api/memory/topics")),
    prefetchKept("/api/memory/timeline", () => readTimeline("/api/memory/timeline")),
    prefetchKept("/api/memory/recent", () => readRecent("/api/memory/recent")),
    prefetchKept("/api/memory/core", () => readCore("/api/memory/core")),
  ]);
}
