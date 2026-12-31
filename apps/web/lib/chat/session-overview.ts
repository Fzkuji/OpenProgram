/**
 * Derived Session Overview data (Outputs, Subagents, Sources).
 *
 * Pure merge over persisted `session_artifacts` snapshots plus live
 * transcript rows so the right-sidebar Overview panel stays up to date during
 * streaming without adding any persistent storage. A sub-agent is its card: the
 * branch it runs on carries no state and is not listed beside it.
 */
import type { ChatMsg } from "./transcript/model/rows.ts";
import { previewTarget } from "./transcript/file-outputs.ts";
import { parseSearchSources, sourceDomain } from "./transcript/web-sources.ts";

export interface OverviewOutput {
  path: string;
  name: string;
  tool: string;
  updated_at: number;
}

export interface OverviewSubagent {
  id: string;
  label: string;
  status: string;
  job_id?: string | null;
  head_msg_id?: string | null;
  session_id?: string | null;
  /** Transcript rows: its card, and the reply the card hangs off. */
  card_id?: string | null;
  anchor_id?: string | null;
  updated_at: number;
}

export interface OverviewSource {
  kind: "file" | "url";
  target: string;
  label: string;
  tool: string;
  updated_at: number;
}

export interface SessionArtifacts {
  session_id?: string;
  outputs: OverviewOutput[];
  subagents: OverviewSubagent[];
  sources: OverviewSource[];
  project_id?: string | null;
  project_path?: string | null;
}

export interface OverviewProjectRef {
  id: string;
  path: string;
}

export const EMPTY_SESSION_ARTIFACTS: SessionArtifacts = {
  outputs: [],
  subagents: [],
  sources: [],
  project_id: null,
  project_path: null,
};

const EDIT_TOOLS = new Set(["write", "write_file", "edit", "edit_file", "apply_patch"]);
const FILE_READ_TOOLS = new Set(["read", "read_file", "view_file", "pdf"]);
const PAGE_FETCH_TOOLS = new Set(["web_fetch", "webfetch", "read_url_content", "fetch", "fetch_url"]);
const SEARCH_TOOLS = new Set(["web_search", "websearch", "search_web"]);
const PATH_KEYS = ["file_path", "path", "target_file", "filename"] as const;
const URL_KEYS = ["url", "uri"] as const;
const PATCH_FILE_RE = /^\*\*\*\s+(?:Update|Add|Delete)\s+File:\s+(.+?)\s*$/gm;
const MD_LINK_RE = /\[([^\]]*)\]\((https?:\/\/[^)\s]+)\)/g;
const BARE_URL_RE = /https?:\/\/[^\s<>()"'\]]+/g;

function normalizePath(raw: string): string {
  return raw.trim().replace(/\\/g, "/");
}

function basename(path: string): string {
  const norm = path.replace(/\\/g, "/").replace(/\/+$/, "");
  const idx = norm.lastIndexOf("/");
  return idx >= 0 ? norm.slice(idx + 1) : norm || path;
}

export function safeHttpUrl(raw: unknown): string {
  if (typeof raw !== "string") return "";
  const trimmed = raw.trim().replace(/[.,;:!?]+$/, "");
  if (!trimmed) return "";
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return "";
    return trimmed;
  } catch {
    return "";
  }
}

function parseArgs(raw: unknown): Record<string, unknown> {
  if (raw && typeof raw === "object" && !Array.isArray(raw)) {
    return raw as Record<string, unknown>;
  }
  if (typeof raw !== "string" || !raw.trim()) return {};
  try {
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" && !Array.isArray(parsed)
      ? (parsed as Record<string, unknown>)
      : {};
  } catch {
    return {};
  }
}

function extractPaths(toolName: string, rawInput: unknown): string[] {
  const args = parseArgs(rawInput);
  const found: string[] = [];
  for (const key of PATH_KEYS) {
    const value = args[key];
    if (typeof value === "string" && value.trim()) {
      const norm = normalizePath(value);
      if (norm && !found.includes(norm)) found.push(norm);
    }
  }
  if (toolName === "apply_patch") {
    const patch =
      (typeof args.patch === "string" && args.patch) ||
      (typeof args.input === "string" && args.input) ||
      (typeof rawInput === "string" ? rawInput : "");
    if (patch) {
      PATCH_FILE_RE.lastIndex = 0;
      let match: RegExpExecArray | null;
      while ((match = PATCH_FILE_RE.exec(patch)) !== null) {
        const norm = normalizePath(match[1]);
        if (norm && !found.includes(norm)) found.push(norm);
      }
    }
  }
  return found;
}

function extractSearchSources(rawOutput: unknown): Array<{ url: string; label: string }> {
  const out: Array<{ url: string; label: string }> = [];
  const seen = new Set<string>();
  const add = (rawUrl: unknown, title?: unknown) => {
    const url = safeHttpUrl(rawUrl);
    if (!url || seen.has(url)) return;
    seen.add(url);
    const label = typeof title === "string" && title.trim() ? title.trim() : sourceDomain(url);
    out.push({ url, label });
  };
  const walk = (value: unknown) => {
    if (Array.isArray(value)) {
      for (const item of value) walk(item);
      return;
    }
    if (!value || typeof value !== "object") return;
    const obj = value as Record<string, unknown>;
    if ("url" in obj || "link" in obj || "href" in obj) {
      add(obj.url ?? obj.link ?? obj.href, obj.title ?? obj.name);
    }
    for (const key of ["results", "items", "sources", "pages", "data"]) {
      if (Array.isArray(obj[key])) walk(obj[key]);
    }
  };
  if (typeof rawOutput !== "string") {
    walk(rawOutput);
    return out;
  }
  const trimmed = rawOutput.trim();
  if (!trimmed) return out;
  if (trimmed.startsWith("{") || trimmed.startsWith("[")) {
    try {
      walk(JSON.parse(trimmed));
      if (out.length) return out;
    } catch {
      /* fall through to line/link parsing */
    }
  }
  for (const item of parseSearchSources(trimmed)) {
    add(item.url, item.title);
  }
  MD_LINK_RE.lastIndex = 0;
  let match: RegExpExecArray | null;
  while ((match = MD_LINK_RE.exec(trimmed)) !== null) add(match[2], match[1]);
  BARE_URL_RE.lastIndex = 0;
  while ((match = BARE_URL_RE.exec(trimmed)) !== null) add(match[0]);
  return out;
}

function rowTimestamp(row: ChatMsg): number {
  const extra = row as { updated_at?: number; completed_at?: number; timestamp?: number; created_at?: number };
  const candidates = [
    extra.updated_at,
    extra.completed_at,
    extra.timestamp,
    extra.created_at,
  ];
  for (const val of candidates) {
    if (typeof val === "number" && Number.isFinite(val) && val > 0) return val;
  }
  return 0;
}

interface BlockFacts {
  outputs: string[];
  sources: Array<Pick<OverviewSource, "kind" | "target" | "label">>;
}

/** What one tool step touched. A step that did not change is the same object
 *  in the next update, so its input and result are read once. */
const factsByBlock = new WeakMap<object, BlockFacts>();
function factsOf(block: NonNullable<ChatMsg["blocks"]>[number], tool: string): BlockFacts {
  const known = factsByBlock.get(block);
  if (known) return known;
  const facts: BlockFacts = { outputs: [], sources: [] };
  if (EDIT_TOOLS.has(tool)) facts.outputs = extractPaths(tool, block.input);
  else if (FILE_READ_TOOLS.has(tool)) {
    facts.sources = extractPaths(tool, block.input).map((path) => ({ kind: "file", target: path, label: basename(path) }));
  } else if (PAGE_FETCH_TOOLS.has(tool)) {
    const args = parseArgs(block.input);
    const url = URL_KEYS.map((key) => safeHttpUrl(args[key])).find(Boolean);
    if (url) facts.sources = [{ kind: "url", target: url, label: sourceDomain(url) }];
  } else if (SEARCH_TOOLS.has(tool)) {
    facts.sources = extractSearchSources(block.result).map(({ url, label }) => ({ kind: "url", target: url, label }));
  }
  factsByBlock.set(block, facts);
  return facts;
}

/** Merge persisted server snapshot with live transcript rows. */
export function mergeLiveSessionArtifacts(
  base: SessionArtifacts | null | undefined,
  liveRows: readonly ChatMsg[],
): SessionArtifacts {
  const outputs = new Map<string, { item: OverviewOutput; seq: number }>();
  const sources = new Map<string, { item: OverviewSource; seq: number }>();
  const subagents = new Map<string, { item: OverviewSubagent; seq: number }>();
  let seq = 0;

  const upsertOutput = (item: OverviewOutput) => {
    const path = normalizePath(item.path);
    if (!path) return;
    const prev = outputs.get(path);
    if (!prev || item.updated_at >= prev.item.updated_at) {
      outputs.set(path, { item: { ...item, path, name: item.name || basename(path) }, seq: seq++ });
    }
  };
  const upsertSource = (item: OverviewSource) => {
    const target = item.kind === "url" ? safeHttpUrl(item.target) : normalizePath(item.target);
    if (!target) return;
    const key = `${item.kind}:${target}`;
    const prev = sources.get(key);
    const label =
      prev && item.kind === "url" && item.label === sourceDomain(target) && prev.item.label !== sourceDomain(target)
        ? prev.item.label
        : item.label || (item.kind === "url" ? sourceDomain(target) : basename(target));
    if (!prev || item.updated_at >= prev.item.updated_at) {
      sources.set(key, { item: { ...item, target, label }, seq: seq++ });
    }
  };
  const upsertSubagent = (item: OverviewSubagent) => {
    const id = item.id.trim();
    if (!id) return;
    // A card without a Job is known by its branch only once it has one.
    const before = subagents.has(id) || !item.card_id ? id
      : [...subagents].find(([, entry]) => entry.item.card_id === item.card_id)?.[0] ?? id;
    const prev = subagents.get(before);
    if (before !== id) subagents.delete(before);
    subagents.set(id, {
      item: prev
        ? {
            ...prev.item,
            ...item,
            head_msg_id: item.head_msg_id ?? prev.item.head_msg_id,
            session_id: item.session_id ?? prev.item.session_id,
            updated_at: Math.max(prev.item.updated_at || 0, item.updated_at || 0),
          }
        : item,
      seq: seq++,
    });
  };

  // Seed from persisted server snapshot (oldest -> newest so seq matches order).
  for (const item of [...(base?.outputs ?? [])].reverse()) upsertOutput(item);
  for (const item of [...(base?.sources ?? [])].reverse()) upsertSource(item);
  for (const item of [...(base?.subagents ?? [])].reverse()) upsertSubagent(item);

  // Layer live transcript rows on top so streaming tool calls show immediately.
  for (const row of liveRows) {
    if (!row) continue;
    const ts = rowTimestamp(row);
    // A sub-agent's card is a row of its own or folded into the reply that started it.
    for (const card of [row, ...(row.attachCards ?? [])]) {
      const attach = card.attach;
      if (!attach) continue;
      const id = String(attach.job_id || attach.execution_id || attach.head_id || card.id || "").trim();
      if (!id) continue;
      upsertSubagent({
        id,
        label: String(attach.label || attach.prompt?.slice(0, 80) || id).trim(),
        status: String(attach.result_status || attach.status || "running"),
        job_id: attach.job_id ?? null,
        head_msg_id: attach.head_id ?? null,
        session_id: attach.session_id ?? null,
        card_id: card.id,
        anchor_id: row.id,
        updated_at: rowTimestamp(card) || ts,
      });
    }
    for (const block of row.blocks ?? []) {
      if (!block || block.type !== "tool") continue;
      const tool = (block.tool || "").trim().toLowerCase();
      if (!tool) continue;
      const facts = factsOf(block, tool);
      for (const path of facts.outputs) upsertOutput({ path, name: basename(path), tool, updated_at: ts });
      for (const source of facts.sources) upsertSource({ ...source, tool, updated_at: ts });
    }
  }

  const ordered = <T extends { updated_at: number }>(map: Map<string, { item: T; seq: number }>): T[] =>
    [...map.values()]
      .sort((a, b) => (b.seq - a.seq) || ((b.item.updated_at || 0) - (a.item.updated_at || 0)))
      .map((entry) => entry.item);

  return {
    session_id: base?.session_id,
    outputs: ordered(outputs),
    subagents: ordered(subagents),
    sources: ordered(sources),
    project_id: base?.project_id ?? null,
    project_path: base?.project_path ?? null,
  };
}

/** Resolve a file path from Overview into `{ projectId, path }` for `openFileTab`. */
export function resolveOverviewFileTarget(
  rawPath: string,
  project: OverviewProjectRef | null | undefined,
): { projectId: string; path: string } | null {
  const normalized = normalizePath(rawPath);
  if (!normalized || !project?.id) return null;
  const isAbs = normalized.startsWith("/") || /^[A-Za-z]:\//.test(normalized);
  if (isAbs) {
    const target = previewTarget(normalized, project);
    return target.projectId && !target.readOnly ? { projectId: target.projectId, path: target.path } : null;
  }
  if (normalized.split("/").some((part) => !part || part === "." || part === "..")) {
    return null;
  }
  return { projectId: project.id, path: normalized };
}
