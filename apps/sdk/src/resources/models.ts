/**
 * Models resource — query enabled/active models, switch conversation model, and check routing health.
 */

import { OpenProgramError } from "../errors.js";
import type { HttpTransport } from "../http.js";
import type {
  ActiveModelsResponse,
  EnabledModelsResponse,
  ModelInfo,
  RequestOptions,
  SetModelOptions,
} from "../types.js";

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

function normalizeModel(raw: Record<string, unknown>): ModelInfo | null {
  const provider = typeof raw.provider === "string" ? raw.provider : "";
  const modelId = typeof raw.id === "string" ? raw.id : "";
  if (!provider || !modelId) {
    return null;
  }
  return {
    id: `${provider}/${modelId}`,
    modelId,
    provider,
    name: typeof raw.name === "string" && raw.name ? raw.name : modelId,
    raw,
  };
}

export class ModelsResource {
  private readonly http: HttpTransport;

  constructor(http: HttpTransport) {
    this.http = http;
  }

  /** List enabled models via `GET /api/models/enabled`. */
  async list(options: RequestOptions & { probeLocal?: boolean } = {}): Promise<ModelInfo[]> {
    const res = await this.listEnabled(options);
    return res.models;
  }

  /** Fetch enabled models and provider picker states via `GET /api/models/enabled`. */
  async listEnabled(
    options: RequestOptions & { probeLocal?: boolean } = {},
  ): Promise<EnabledModelsResponse> {
    const res = await this.http.request<Record<string, unknown>>({
      method: "GET",
      path: "/api/models/enabled",
      query: options.probeLocal ? { probe: "local" } : undefined,
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    const rec = asRecord(res);
    const rawModels = Array.isArray(rec.models) ? rec.models : [];
    const models: ModelInfo[] = [];
    for (const item of rawModels) {
      if (item && typeof item === "object") {
        const normalized = normalizeModel(item as Record<string, unknown>);
        if (normalized) {
          models.push(normalized);
        }
      }
    }
    return {
      models,
      providers: asRecord(rec.providers),
      raw: rec,
    };
  }

  /** List models for the active runtime provider via `GET /api/models`. */
  async listActive(options: RequestOptions = {}): Promise<ActiveModelsResponse> {
    const res = await this.http.request<Record<string, unknown>>({
      method: "GET",
      path: "/api/models",
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    const rec = asRecord(res);
    return {
      provider: String(rec.provider ?? "none"),
      current: typeof rec.current === "string" ? rec.current : null,
      models: Array.isArray(rec.models) ? rec.models.map(String) : [],
      raw: rec,
    };
  }

  /**
   * Switch the active model via `POST /api/model`.
   * Accepts `"provider/model"` (matching `openprogram.interfaces.sdk`) or a bare model ID with `options.provider`.
   */
  async set(model: string, options: SetModelOptions = {}): Promise<Record<string, unknown>> {
    let provider = options.provider;
    let modelId = model.trim();
    if (!provider && modelId.includes("/")) {
      const slash = modelId.indexOf("/");
      provider = modelId.slice(0, slash);
      modelId = modelId.slice(slash + 1);
    }
    if (!modelId) {
      throw new OpenProgramError("Model identifier must be non-empty", {
        code: "invalid_argument",
      });
    }
    const body: Record<string, unknown> = { model: modelId };
    if (provider) body.provider = provider;
    if (options.sessionId !== undefined) body.session_id = options.sessionId;
    if (options.branchId !== undefined) body.branch_id = options.branchId;
    if (options.expectedBranchId !== undefined) body.expected_branch_id = options.expectedBranchId;

    const res = await this.http.request<Record<string, unknown>>({
      method: "POST",
      path: "/api/model",
      body,
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    return asRecord(res);
  }

  /** Fetch adaptive model router SLA health via `GET /api/routing/health`. */
  async routingHealth(options: RequestOptions = {}): Promise<Record<string, unknown>> {
    const res = await this.http.request<Record<string, unknown>>({
      method: "GET",
      path: "/api/routing/health",
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    return asRecord(res);
  }
}
