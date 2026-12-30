/**
 * `OpenProgramClient` — the main entry point for `@openprogram/sdk`.
 */

import { HttpTransport } from "./http.js";
import { AgentsResource } from "./resources/agents.js";
import { ApprovalsResource } from "./resources/approvals.js";
import { MemoryResource } from "./resources/memory.js";
import { ModelsResource } from "./resources/models.js";
import { SessionsResource } from "./resources/sessions.js";
import { TurnsResource } from "./resources/turns.js";
import { WorkflowsResource } from "./resources/workflows.js";
import type {
  HealthStatus,
  OpenProgramClientOptions,
  RequestOptions,
  ServerIdentity,
} from "./types.js";
import { WorkerSocket } from "./ws.js";

const DEFAULT_CLIENT_NAME = "openprogram-sdk-ts";
const DEFAULT_CLIENT_VERSION = "0.1.0";

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

export class OpenProgramClient {
  readonly baseUrl: string;
  readonly sessions: SessionsResource;
  readonly turns: TurnsResource;
  /** Alias for {@link turns} so `client.chat.run(...)` and `client.chat.stream(...)` work interchangeably. */
  readonly chat: TurnsResource;
  readonly approvals: ApprovalsResource;
  readonly models: ModelsResource;
  readonly agents: AgentsResource;
  readonly memory: MemoryResource;
  readonly workflows: WorkflowsResource;

  private readonly http: HttpTransport;
  private readonly socket: WorkerSocket;

  constructor(options: OpenProgramClientOptions = {}) {
    this.http = new HttpTransport({
      baseUrl: options.baseUrl,
      token: options.token,
      timeoutMs: options.timeoutMs,
      headers: options.headers,
      fetch: options.fetch,
    });
    this.baseUrl = this.http.baseUrl;

    this.socket = new WorkerSocket({
      baseUrl: this.baseUrl,
      token: options.token,
      headers: options.headers,
      timeoutMs: options.timeoutMs,
      WebSocket: options.WebSocket,
      protocols: options.wsProtocols,
      reconnect: options.reconnect,
    });

    this.sessions = new SessionsResource(this.http, this.socket);
    this.turns = new TurnsResource(this.socket, this.http, {
      clientName: options.clientName ?? DEFAULT_CLIENT_NAME,
      clientVersion: options.clientVersion ?? DEFAULT_CLIENT_VERSION,
    });
    this.chat = this.turns;
    this.approvals = new ApprovalsResource(this.http);
    this.models = new ModelsResource(this.http);
    this.agents = new AgentsResource(this.http);
    this.memory = new MemoryResource(this.http);
    this.workflows = new WorkflowsResource(this.http);
  }

  /** Worker identity announced during the WebSocket `worker_capabilities` handshake. */
  get server(): ServerIdentity | undefined {
    return this.socket.server;
  }

  /** Capability flags announced by the Worker on the active WebSocket connection. */
  get capabilities(): ReadonlySet<string> {
    return this.socket.capabilities;
  }

  /** Check Worker liveness and product version (`GET /healthz`). */
  async health(options: RequestOptions = {}): Promise<HealthStatus> {
    const res = await this.http.request<Record<string, unknown>>({
      method: "GET",
      path: "/healthz",
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    const rec = asRecord(res);
    return {
      status: String(rec.status ?? "unknown"),
      version: typeof rec.version === "string" ? rec.version : undefined,
      raw: rec,
    };
  }

  /** Open the WebSocket connection eagerly and wait for `worker_capabilities`. */
  async connect(signal?: AbortSignal): Promise<ServerIdentity | undefined> {
    await this.socket.connect(signal);
    return this.socket.server;
  }

  /** Close the underlying WebSocket connection and release pending listeners. */
  close(): void {
    this.socket.close();
  }
}

export interface OpenProgramClient {
  [Symbol.asyncDispose](): Promise<void>;
}

if (typeof Symbol !== "undefined" && typeof Symbol.asyncDispose === "symbol") {
  Object.defineProperty(OpenProgramClient.prototype, Symbol.asyncDispose, {
    value(this: OpenProgramClient): Promise<void> {
      this.close();
      return Promise.resolve();
    },
    configurable: true,
  });
}
