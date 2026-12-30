/**
 * Agents resource — list, inspect, create, update, duplicate, and delete saved Agents.
 */

import type { HttpTransport } from "../http.js";
import { encodePathSegment } from "../http.js";
import type {
  AgentInfo,
  CreateAgentOptions,
  RequestOptions,
  UpdateAgentOptions,
} from "../types.js";

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

function normalizeAgent(raw: Record<string, unknown>): AgentInfo {
  const modelObj = asRecord(raw.model);
  const model =
    typeof raw.model === "string"
      ? raw.model
      : typeof modelObj.provider === "string" && typeof modelObj.id === "string"
        ? `${modelObj.provider}/${modelObj.id}`
        : null;
  return {
    id: String(raw.id ?? ""),
    name: String(raw.name ?? ""),
    default: Boolean(raw.default),
    builtin: typeof raw.builtin === "boolean" ? raw.builtin : undefined,
    model,
    revision: typeof raw.revision === "number" ? raw.revision : undefined,
    updatedAt: typeof raw.updated_at === "number" ? raw.updated_at : undefined,
    raw,
  };
}

export class AgentsResource {
  private readonly http: HttpTransport;

  constructor(http: HttpTransport) {
    this.http = http;
  }

  /** List saved Agents via `GET /api/agents`. */
  async list(options: RequestOptions = {}): Promise<AgentInfo[]> {
    const res = await this.http.request<Record<string, unknown>>({
      method: "GET",
      path: "/api/agents",
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    const rows = Array.isArray(res?.agents) ? res.agents : [];
    return rows
      .filter((row): row is Record<string, unknown> => Boolean(row && typeof row === "object"))
      .map(normalizeAgent);
  }

  /** Fetch one saved Agent via `GET /api/agents/{agentId}`. */
  async get(agentId: string, options: RequestOptions = {}): Promise<AgentInfo> {
    const res = await this.http.request<Record<string, unknown>>({
      method: "GET",
      path: `/api/agents/${encodePathSegment(agentId)}`,
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    return normalizeAgent(asRecord(res?.agent ?? res));
  }

  /** Create a new Agent via `POST /api/agents`. */
  async create(options: CreateAgentOptions): Promise<AgentInfo> {
    const body: Record<string, unknown> = { name: options.name };
    if (options.id !== undefined) body.id = options.id;
    if (options.provider !== undefined) body.provider = options.provider;
    if (options.modelId !== undefined) body.model_id = options.modelId;
    if (options.thinkingEffort !== undefined) body.thinking_effort = options.thinkingEffort;

    const res = await this.http.request<Record<string, unknown>>({
      method: "POST",
      path: "/api/agents",
      body,
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    return normalizeAgent(asRecord(res?.agent ?? res));
  }

  /** Update an existing Agent via `PATCH /api/agents/{agentId}`. */
  async update(agentId: string, options: UpdateAgentOptions): Promise<AgentInfo> {
    const { timeoutMs, signal, headers, expectedRevision, updatedAt, ...rest } = options;
    const body: Record<string, unknown> = { ...rest };
    if (expectedRevision !== undefined) body.expected_revision = expectedRevision;
    if (updatedAt !== undefined) body.updated_at = updatedAt;

    const res = await this.http.request<Record<string, unknown>>({
      method: "PATCH",
      path: `/api/agents/${encodePathSegment(agentId)}`,
      body,
      timeoutMs,
      signal,
      headers,
    });
    return normalizeAgent(asRecord(res?.agent ?? res));
  }

  /** Set an Agent as the default via `POST /api/agents/{agentId}/default`. */
  async setDefault(agentId: string, options: RequestOptions = {}): Promise<AgentInfo> {
    const res = await this.http.request<Record<string, unknown>>({
      method: "POST",
      path: `/api/agents/${encodePathSegment(agentId)}/default`,
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    return normalizeAgent(asRecord(res?.agent ?? res));
  }

  /** Delete an Agent via `DELETE /api/agents/{agentId}`. */
  async delete(agentId: string, options: RequestOptions = {}): Promise<Record<string, unknown>> {
    const res = await this.http.request<Record<string, unknown>>({
      method: "DELETE",
      path: `/api/agents/${encodePathSegment(agentId)}`,
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    return asRecord(res);
  }
}
