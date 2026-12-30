/**
 * Memory resource — bi-temporal knowledge graph CRUD, hybrid search, graph query, and consolidation.
 */

import type { HttpTransport } from "../http.js";
import { encodePathSegment } from "../http.js";
import type {
  AddMemoryOptions,
  ConsolidateMemoriesOptions,
  ListMemoriesOptions,
  MemoryGraphOptions,
  MemoryRecord,
  MemorySearchHit,
  RequestOptions,
  SearchMemoryOptions,
  UpdateMemoryOptions,
} from "../types.js";

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

function normalizeMemory(raw: Record<string, unknown>): MemoryRecord {
  const inner = raw.memory && typeof raw.memory === "object" ? asRecord(raw.memory) : raw;
  return {
    id: String(inner.id ?? inner.memory_id ?? ""),
    content: String(inner.content ?? ""),
    workspaceId: typeof inner.workspace_id === "string" ? inner.workspace_id : undefined,
    memoryType: typeof inner.memory_type === "string" ? inner.memory_type : undefined,
    tags: Array.isArray(inner.tags) ? inner.tags.map(String) : [],
    metadata: asRecord(inner.metadata),
    raw,
  };
}

export class MemoryResource {
  private readonly http: HttpTransport;

  constructor(http: HttpTransport) {
    this.http = http;
  }

  /** Add a bi-temporal memory via `POST /v1/memories`. */
  async add(content: string, options: AddMemoryOptions = {}): Promise<MemoryRecord> {
    const body: Record<string, unknown> = {
      content,
      memory_type: options.memoryType ?? "semantic",
      tags: options.tags ?? [],
      sync_mesh: Boolean(options.syncMesh),
    };
    if (options.workspaceId) body.workspace_id = options.workspaceId;
    if (options.userId) body.user_id = options.userId;
    if (options.agentId) body.agent_id = options.agentId;
    if (options.sessionId) body.session_id = options.sessionId;
    if (options.projectId) body.project_id = options.projectId;
    if (options.metadata !== undefined) body.metadata = options.metadata;
    if (options.validAt !== undefined) body.valid_at = options.validAt;
    if (options.supersedesMemoryId) body.supersedes_memory_id = options.supersedesMemoryId;
    if (options.triples !== undefined) body.triples = options.triples;

    const res = await this.http.request<Record<string, unknown>>({
      method: "POST",
      path: "/v1/memories",
      body,
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    return normalizeMemory(asRecord(res));
  }

  /** List memories via `GET /v1/memories`. */
  async list(options: ListMemoriesOptions = {}): Promise<MemoryRecord[]> {
    const res = await this.http.request<Record<string, unknown>>({
      method: "GET",
      path: "/v1/memories",
      query: {
        workspace_id: options.workspaceId,
        user_id: options.userId,
        agent_id: options.agentId,
        session_id: options.sessionId,
        project_id: options.projectId,
        memory_type: options.memoryType,
        include_invalid: options.includeInvalid ? "true" : "false",
        limit: options.limit ?? 100,
      },
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    const rows = Array.isArray(res?.memories) ? res.memories : [];
    return rows
      .filter((row): row is Record<string, unknown> => Boolean(row && typeof row === "object"))
      .map(normalizeMemory);
  }

  /** Fetch one memory and its graph context via `GET /v1/memories/{memoryId}`. */
  async get(memoryId: string, options: RequestOptions = {}): Promise<MemoryRecord> {
    const res = await this.http.request<Record<string, unknown>>({
      method: "GET",
      path: `/v1/memories/${encodePathSegment(memoryId)}`,
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    return normalizeMemory(asRecord(res));
  }

  /** Update a memory via `PATCH /v1/memories/{memoryId}`. */
  async update(memoryId: string, options: UpdateMemoryOptions): Promise<MemoryRecord> {
    const body: Record<string, unknown> = {};
    if (options.content !== undefined) body.content = options.content;
    if (options.tags !== undefined) body.tags = options.tags;
    if (options.metadata !== undefined) body.metadata = options.metadata;
    if (options.invalidAt !== undefined) body.invalid_at = options.invalidAt;

    const res = await this.http.request<Record<string, unknown>>({
      method: "PATCH",
      path: `/v1/memories/${encodePathSegment(memoryId)}`,
      body,
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    return normalizeMemory(asRecord(res));
  }

  /** Soft- or hard-delete a memory via `DELETE /v1/memories/{memoryId}`. */
  async delete(
    memoryId: string,
    options: RequestOptions & { hard?: boolean } = {},
  ): Promise<Record<string, unknown>> {
    const res = await this.http.request<Record<string, unknown>>({
      method: "DELETE",
      path: `/v1/memories/${encodePathSegment(memoryId)}`,
      query: options.hard ? { hard: "true" } : undefined,
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    return asRecord(res);
  }

  /** Run hybrid lexical + vector + graph + temporal memory search via `POST /v1/memories/search`. */
  async search(query: string, options: SearchMemoryOptions = {}): Promise<MemorySearchHit[]> {
    const body: Record<string, unknown> = {
      query,
      top_k: options.topK ?? 10,
      graph_hops: options.graphHops ?? 2,
    };
    if (options.workspaceId) body.workspace_id = options.workspaceId;
    if (options.userId) body.user_id = options.userId;
    if (options.agentId) body.agent_id = options.agentId;
    if (options.sessionId) body.session_id = options.sessionId;
    if (options.projectId) body.project_id = options.projectId;
    if (options.memoryType) body.memory_type = options.memoryType;
    if (options.tags) body.tags = options.tags;
    if (options.validAt !== undefined) body.valid_at = options.validAt;
    if (options.asOfRecordedAt !== undefined) body.as_of_recorded_at = options.asOfRecordedAt;
    if (options.includeInvalid !== undefined) body.include_invalid = options.includeInvalid;

    const res = await this.http.request<Record<string, unknown>>({
      method: "POST",
      path: "/v1/memories/search",
      body,
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    const hits = Array.isArray(res?.hits) ? res.hits : [];
    return hits
      .filter((h): h is Record<string, unknown> => Boolean(h && typeof h === "object"))
      .map((h) => ({
        memory: h.memory && typeof h.memory === "object" ? asRecord(h.memory) : undefined,
        score: typeof h.score === "number" ? h.score : undefined,
        raw: h,
      }));
  }

  /** Time-travel query across knowledge graph entities & edges via `GET /v1/memories/graph`. */
  async queryGraph(options: MemoryGraphOptions = {}): Promise<Record<string, unknown>> {
    const res = await this.http.request<Record<string, unknown>>({
      method: "GET",
      path: "/v1/memories/graph",
      query: {
        workspace_id: options.workspaceId,
        entity: options.entity,
        relation: options.relation,
        valid_at: options.validAt,
        as_of_recorded_at: options.asOfRecordedAt,
        hops: options.hops ?? 2,
        include_invalid: options.includeInvalid ? "true" : "false",
      },
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    return asRecord(res);
  }

  /** Consolidate overlapping memories via `POST /v1/memories/consolidate`. */
  async consolidate(options: ConsolidateMemoriesOptions = {}): Promise<Record<string, unknown>> {
    const body: Record<string, unknown> = {
      similarity_threshold: options.similarityThreshold ?? 0.88,
      dry_run: Boolean(options.dryRun),
    };
    if (options.workspaceId) body.workspace_id = options.workspaceId;
    const res = await this.http.request<Record<string, unknown>>({
      method: "POST",
      path: "/v1/memories/consolidate",
      body,
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    return asRecord(res);
  }
}
