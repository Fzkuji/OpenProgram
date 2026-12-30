/**
 * Workflows resource — list, invoke, inspect, signal, query, fork, cancel, and stream durable workflows.
 */

import type { HttpTransport } from "../http.js";
import { encodePathSegment } from "../http.js";
import type {
  ListWorkflowRunsOptions,
  RequestOptions,
  RunWorkflowOptions,
  WorkflowCancelOptions,
  WorkflowDefinition,
  WorkflowForkOptions,
  WorkflowRun,
  WorkflowSseEvent,
  WorkflowStreamOptions,
} from "../types.js";

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

function normalizeDefinition(raw: Record<string, unknown>): WorkflowDefinition {
  return {
    name: String(raw.name ?? ""),
    description: String(raw.description ?? ""),
    maxRetries: typeof raw.max_retries === "number" ? raw.max_retries : undefined,
    defaultMaxConcurrency:
      typeof raw.default_max_concurrency === "number" ? raw.default_max_concurrency : undefined,
    version:
      typeof raw.version === "string" || typeof raw.version === "number" ? raw.version : undefined,
    raw,
  };
}

function normalizeRun(raw: Record<string, unknown>): WorkflowRun {
  const inner = raw.run && typeof raw.run === "object" ? asRecord(raw.run) : raw;
  return {
    executionId: String(inner.execution_id ?? inner.run_id ?? inner.id ?? ""),
    workflowName: typeof inner.workflow_name === "string" ? inner.workflow_name : undefined,
    status: typeof inner.status === "string" ? inner.status : undefined,
    sessionId: typeof inner.session_id === "string" ? inner.session_id : undefined,
    workspaceId: typeof inner.workspace_id === "string" ? inner.workspace_id : undefined,
    raw,
  };
}

export class WorkflowsResource {
  private readonly http: HttpTransport;

  constructor(http: HttpTransport) {
    this.http = http;
  }

  /** List registered durable workflows via `GET /api/workflows`. */
  async list(options: RequestOptions = {}): Promise<WorkflowDefinition[]> {
    const res = await this.http.request<Record<string, unknown>>({
      method: "GET",
      path: "/api/workflows",
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    const rows = Array.isArray(res?.workflows) ? res.workflows : [];
    return rows
      .filter((row): row is Record<string, unknown> => Boolean(row && typeof row === "object"))
      .map(normalizeDefinition);
  }

  /** Start registered workflow `name` via `POST /api/workflows/{name}/run`. */
  async run(name: string, options: RunWorkflowOptions = {}): Promise<WorkflowRun> {
    const body: Record<string, unknown> = {
      input_data: options.inputData ?? {},
    };
    if (options.executionId !== undefined) body.execution_id = options.executionId;
    if (options.sessionId !== undefined) body.session_id = options.sessionId;
    if (options.maxConcurrency !== undefined) {
      body.max_concurrency = Math.trunc(options.maxConcurrency);
    }
    if (options.workspaceId !== undefined) body.workspace_id = options.workspaceId;

    const res = await this.http.request<Record<string, unknown>>({
      method: "POST",
      path: `/api/workflows/${encodePathSegment(name)}/run`,
      body,
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    return normalizeRun(asRecord(res));
  }

  /** List workflow runs via `GET /api/workflows/runs`. */
  async listRuns(options: ListWorkflowRunsOptions = {}): Promise<WorkflowRun[]> {
    const res = await this.http.request<Record<string, unknown>>({
      method: "GET",
      path: "/api/workflows/runs",
      query: {
        status: options.status,
        workflow_name: options.workflowName,
        limit: options.limit,
      },
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    const rows = Array.isArray(res?.runs) ? res.runs : [];
    return rows
      .filter((row): row is Record<string, unknown> => Boolean(row && typeof row === "object"))
      .map(normalizeRun);
  }

  /** Fetch workflow step diagram via `GET /api/workflows/{name}/diagram`. */
  async diagram(
    name: string,
    options: RequestOptions & { runId?: string } = {},
  ): Promise<Record<string, unknown>> {
    const res = await this.http.request<Record<string, unknown>>({
      method: "GET",
      path: `/api/workflows/${encodePathSegment(name)}/diagram`,
      query: { run_id: options.runId },
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    return asRecord(res);
  }

  /** Deliver a signal to a waiting workflow run via `POST /api/workflows/runs/{executionId}/signal`. */
  async signalRun(
    executionId: string,
    signalKey: string,
    payload: unknown = null,
    options: RequestOptions = {},
  ): Promise<Record<string, unknown>> {
    const res = await this.http.request<Record<string, unknown>>({
      method: "POST",
      path: `/api/workflows/runs/${encodePathSegment(executionId)}/signal`,
      body: { signal_key: signalKey, payload },
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    return asRecord(res);
  }

  /** Query a workflow run without mutating it via `POST /api/workflows/runs/{executionId}/query`. */
  async queryRun(
    executionId: string,
    queryName: string,
    args: Record<string, unknown> = {},
    options: RequestOptions = {},
  ): Promise<Record<string, unknown>> {
    const res = await this.http.request<Record<string, unknown>>({
      method: "POST",
      path: `/api/workflows/runs/${encodePathSegment(executionId)}/query`,
      body: { query_name: queryName, args },
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    return asRecord(res);
  }

  /** Fork a workflow run from `options.fromStep` via `POST /api/workflows/runs/{executionId}/fork`. */
  async forkRun(
    executionId: string,
    options: WorkflowForkOptions,
  ): Promise<Record<string, unknown>> {
    const body: Record<string, unknown> = { from_step: options.fromStep };
    if (options.overrideInput !== undefined) body.override_input = options.overrideInput;
    const res = await this.http.request<Record<string, unknown>>({
      method: "POST",
      path: `/api/workflows/runs/${encodePathSegment(executionId)}/fork`,
      body,
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    return asRecord(res);
  }

  /** Cancel a workflow run via `POST /api/workflows/runs/{executionId}/cancel`. */
  async cancelRun(
    executionId: string,
    options: WorkflowCancelOptions = {},
  ): Promise<Record<string, unknown>> {
    const body: Record<string, unknown> = {};
    if (options.reason !== undefined) body.reason = options.reason;
    const res = await this.http.request<Record<string, unknown>>({
      method: "POST",
      path: `/api/workflows/runs/${encodePathSegment(executionId)}/cancel`,
      body,
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    return asRecord(res);
  }

  /** Stream Server-Sent Events for a workflow run via `GET /api/workflows/runs/{runId}/stream`. */
  streamRun(
    runId: string,
    options: WorkflowStreamOptions = {},
  ): AsyncIterable<WorkflowSseEvent> {
    const query: Array<[string, string]> = [];
    if (options.afterSeq && options.afterSeq > 0) {
      query.push(["after_seq", String(Math.trunc(options.afterSeq))]);
    }
    if (options.once) {
      query.push(["once", "true"]);
    }
    if (options.closeOnTerminal) {
      query.push(["close_on_terminal", "true"]);
    }
    return this.http.streamSse({
      path: `/api/workflows/runs/${encodePathSegment(runId)}/stream`,
      query,
      lastEventId: options.lastEventId,
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
  }

  /** List dead-lettered workflow failures via `GET /api/workflows/dlq`. */
  async listDeadLetters(
    options: RequestOptions & { status?: string; limit?: number } = {},
  ): Promise<Record<string, unknown>[]> {
    const res = await this.http.request<Record<string, unknown>>({
      method: "GET",
      path: "/api/workflows/dlq",
      query: { status: options.status, limit: options.limit ?? 100 },
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    const rows = Array.isArray(res?.dlq) ? res.dlq : [];
    return rows.filter((row): row is Record<string, unknown> => Boolean(row && typeof row === "object"));
  }

  /** Replay one dead-lettered workflow failure via `POST /api/workflows/dlq/{dlqId}/replay`. */
  async replayDeadLetter(
    dlqId: string,
    options: RequestOptions & { overrideInput?: Record<string, unknown> } = {},
  ): Promise<Record<string, unknown>> {
    const res = await this.http.request<Record<string, unknown>>({
      method: "POST",
      path: `/api/workflows/dlq/${encodePathSegment(dlqId)}/replay`,
      body: { override_input: options.overrideInput ?? {} },
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    return asRecord(res);
  }
}
