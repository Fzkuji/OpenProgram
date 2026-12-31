/**
 * Shared types for the Memory page.
 * Pulled out of memory-page.tsx so subcomponents can import
 * what they need without dragging the main page in.
 */

export interface TopicPage {
  path: string;
  title: string;
  type: string;
  size: number;
  mtime: number;
}

export interface TimelineDay {
  date: string;
  size: number;
  mtime: number;
}

export interface TimelineDisplayDay extends TimelineDay {
  dayLabel: string;
  weekday: string;
}

export interface TimelinePeriodEntry extends TimelineDay {
  label: string;
}

export interface TimelineMonthGroup {
  key: string;
  label: string;
  entries: TimelinePeriodEntry[];
  days: TimelineDisplayDay[];
}

export interface TimelineYearGroup {
  year: string;
  entryCount: number;
  entries: TimelinePeriodEntry[];
  months: TimelineMonthGroup[];
}

/**
 * One memory paragraph, as the derived recent view records it.
 * Field names match what `rebuild_derived_views` writes into
 * `recent_events.jsonl` — tests/unit/memory/test_memory_recent_contract.py
 * fails if either side renames one. `when` is null on a unit whose
 * date comes only from its evidence rows.
 */
export interface RecentEvent {
  memory_id: string;
  topic_path: string;
  content: string;
  when: string | null;
}

export interface CoreBlockInfo {
  memory_id: string;
  headings: string[];
  preview: string;
  tokens: number;
  kept: boolean;
  pinned: boolean;
}

export interface RecallHit {
  event_id?: string;
  path?: string;
  line?: number;
  headings?: string[];
  content?: string;
  refs?: string[];
  origin?: string;
  matched_by?: string[];
  lexical_score?: number;
  bm25_score?: number;
  coverage?: number;
  similarity?: number;
  score?: number;
  final_score?: number;
  passed_recall?: boolean;
  filter_reason?: string;
}

export interface RecallResponse {
  query: string;
  method: string;
  resolved_method: string;
  embedding_model?: string;
  multilingual?: boolean;
  cjk_bypassed?: boolean;
  results: RecallHit[];
  filtered_out: RecallHit[];
  error?: string;
}

export interface MemorySpaceItem {
  id: string;
  kind: "personal" | "project" | "agent";
  name: string;
  path?: string;
  has_memory: boolean;
  topic_files: number;
  blocks: number;
  core_exists: boolean;
  last_outcome: string | null;
  last_failure_code: string | null;
}

export interface MemorySpacesResponse {
  personal: MemorySpaceItem;
  projects: MemorySpaceItem[];
  agents: MemorySpaceItem[];
}

/**
 * The five surfaces of the Memory page: `topics` is editable semantic memory;
 * `timeline` and `recent` are derived views; `core` is the system-prompt block;
 * `recall` tests live retrieval and scoring.
 */
export type Tab = "topics" | "timeline" | "recent" | "core" | "recall";

export interface EditorState {
  content: string;
  viewMode: "edit" | "preview" | "history";
}
