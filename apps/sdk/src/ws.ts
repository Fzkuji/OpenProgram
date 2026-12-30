/**
 * Zero-dependency WebSocket transport for the OpenProgram Worker `/ws` protocol.
 *
 * Features:
 * - Standard Web `WebSocket` (Node 20+/22+, Bun, Edge, browser) or injectable factory/constructor.
 * - `worker_capabilities` readiness handshake & server identity tracking.
 * - `history_fragment` frame reassembly.
 * - Broadcast sequence cursor tracking (`lastSeq`) + bounded exponential-backoff reconnect with `replay_frames`.
 * - Request/response `ask()` with Worker `operation_error`, `action_error`, and `forbidden` error mapping.
 */

import {
  AuthError,
  ConnectionError,
  OpenProgramError,
  TimeoutError,
} from "./errors.js";
import { createAbortError, normalizeBaseUrl } from "./http.js";
import type {
  ReconnectOptions,
  ServerIdentity,
  WebSocketCloseEventLike,
  WebSocketConnectOptions,
  WebSocketConstructorLike,
  WebSocketFactory,
  WebSocketLike,
  WebSocketMessageEventLike,
} from "./types.js";

const WS_OPEN = 1;
const READY_FRAME_TYPE = "worker_capabilities";
const DEFAULT_CONNECT_TIMEOUT_MS = 10_000;
const DEFAULT_ASK_TIMEOUT_MS = 30_000;
const DEFAULT_RECONNECT_MAX_ATTEMPTS = 5;
const DEFAULT_RECONNECT_BASE_DELAY_MS = 250;
const DEFAULT_RECONNECT_MAX_DELAY_MS = 8_000;

/** Close codes indicating an authentication/authorization failure (never retry). */
const AUTH_CLOSE_CODES = new Set([1008, 4401, 4403]);

export type WireFrame = Record<string, unknown>;

export interface WorkerSocketConfig {
  baseUrl?: string;
  token?: string;
  headers?: Record<string, string>;
  timeoutMs?: number;
  WebSocket?: WebSocketConstructorLike | WebSocketFactory;
  protocols?: string | string[];
  reconnect?: ReconnectOptions;
}

export interface FrameSubscription {
  next(options?: { timeoutMs?: number; signal?: AbortSignal }): Promise<WireFrame>;
  unsubscribe(): void;
}

interface InternalListener {
  readonly bound: boolean;
  readonly wants: (frame: WireFrame) => boolean;
  readonly queue: Array<WireFrame | OpenProgramError>;
  waiter: {
    resolve: (value: WireFrame) => void;
    reject: (reason: unknown) => void;
  } | null;
}

export function toWebSocketUrl(baseUrl: string): string {
  const url = new URL(normalizeBaseUrl(baseUrl));
  url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
  const trimmedPath = url.pathname.replace(/\/+$/, "");
  url.pathname = `${trimmedPath}/ws`;
  return url.toString();
}

export function defaultSleep(ms: number, signal?: AbortSignal): Promise<void> {
  if (signal?.aborted) {
    return Promise.reject(createAbortError(signal.reason));
  }
  if (ms <= 0) {
    return Promise.resolve();
  }
  return new Promise<void>((resolve, reject) => {
    const onAbort = (): void => {
      clearTimeout(timer);
      reject(createAbortError(signal?.reason));
    };
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    signal?.addEventListener("abort", onAbort, { once: true });
  });
}

function raceWithSignal<T>(promise: Promise<T>, signal?: AbortSignal): Promise<T> {
  if (!signal) {
    return promise;
  }
  if (signal.aborted) {
    return Promise.reject(createAbortError(signal.reason));
  }
  return new Promise<T>((resolve, reject) => {
    const onAbort = (): void => {
      reject(createAbortError(signal.reason));
    };
    signal.addEventListener("abort", onAbort, { once: true });
    promise.then(
      (value) => {
        signal.removeEventListener("abort", onAbort);
        resolve(value);
      },
      (err) => {
        signal.removeEventListener("abort", onAbort);
        reject(err);
      },
    );
  });
}

function isConstructor(
  candidate: WebSocketConstructorLike | WebSocketFactory,
): candidate is WebSocketConstructorLike {
  if (candidate === (globalThis.WebSocket as unknown)) {
    return true;
  }
  const proto = (candidate as { prototype?: Record<string, unknown> }).prototype;
  return Boolean(proto && typeof proto.send === "function");
}

function instantiateWebSocket(
  wsImpl: WebSocketConstructorLike | WebSocketFactory,
  url: string,
  connectOptions: WebSocketConnectOptions,
): WebSocketLike {
  if (!isConstructor(wsImpl)) {
    return wsImpl(url, connectOptions);
  }
  const hasHeaders = Boolean(connectOptions.headers && Object.keys(connectOptions.headers).length > 0);
  if (hasHeaders) {
    const optsArg: WebSocketConnectOptions = connectOptions.protocols
      ? { headers: connectOptions.headers, protocols: connectOptions.protocols }
      : { headers: connectOptions.headers };
    try {
      return new wsImpl(url, optsArg);
    } catch (err) {
      // Strict browser WHATWG WebSocket throws SyntaxError/TypeError when given
      // an options object instead of a protocol string/array.
      if (err instanceof Error && (err.name === "SyntaxError" || err.name === "TypeError")) {
        return connectOptions.protocols
          ? new wsImpl(url, connectOptions.protocols)
          : new wsImpl(url);
      }
      throw err;
    }
  }
  return connectOptions.protocols
    ? new wsImpl(url, connectOptions.protocols)
    : new wsImpl(url);
}

class FragmentReassembler {
  private readonly buffers = new Map<string, Map<number, string>>();

  decode(frame: WireFrame): WireFrame | null {
    if (frame.type !== "history_fragment") {
      return frame;
    }
    const data = frame.data as Record<string, unknown> | undefined;
    if (!data || typeof data.id !== "string" || typeof data.index !== "number" || typeof data.text !== "string") {
      return null;
    }
    let parts = this.buffers.get(data.id);
    if (!parts) {
      parts = new Map<number, string>();
      this.buffers.set(data.id, parts);
    }
    parts.set(data.index, data.text);
    if (!data.final) {
      return null;
    }
    this.buffers.delete(data.id);
    const ordered: string[] = [];
    for (let i = 0; i <= data.index; i++) {
      const piece = parts.get(i);
      if (piece === undefined) {
        return null;
      }
      ordered.push(piece);
    }
    try {
      const parsed: unknown = JSON.parse(ordered.join(""));
      return parsed && typeof parsed === "object" && !Array.isArray(parsed)
        ? (parsed as WireFrame)
        : null;
    } catch {
      return null;
    }
  }

  clear(): void {
    this.buffers.clear();
  }
}

export class WorkerSocket {
  readonly baseUrl: string;
  readonly wsUrl: string;
  private readonly token?: string;
  private readonly defaultHeaders: Readonly<Record<string, string>>;
  private readonly connectTimeoutMs: number;
  private readonly askTimeoutMs: number;
  private readonly wsImpl: WebSocketConstructorLike | WebSocketFactory;
  private readonly protocols?: string | string[];
  private readonly reconnectEnabled: boolean;
  private readonly maxReconnectAttempts: number;
  private readonly reconnectBaseDelayMs: number;
  private readonly reconnectMaxDelayMs: number;
  private readonly sleepFn: (ms: number, signal?: AbortSignal) => Promise<void>;

  private ws: WebSocketLike | null = null;
  private connectPromise: Promise<void> | null = null;
  private reconnectPromise: Promise<boolean> | null = null;
  private closing = false;
  private closeGen = 0;
  private closeController = new AbortController();
  private closedError: OpenProgramError | null = null;
  private _lastSeq = 0;
  private _server: ServerIdentity | undefined;
  private _capabilities = new Set<string>();
  private readonly fragments = new FragmentReassembler();
  private readonly listeners = new Set<InternalListener>();
  private readonly reconnectCallbacks = new Set<() => void>();
  private detachActiveSocket: (() => void) | null = null;

  constructor(config: WorkerSocketConfig = {}) {
    this.baseUrl = normalizeBaseUrl(config.baseUrl);
    this.wsUrl = toWebSocketUrl(this.baseUrl);
    this.token = config.token;
    this.defaultHeaders = { ...(config.headers ?? {}) };
    this.connectTimeoutMs = Math.min(config.timeoutMs ?? DEFAULT_CONNECT_TIMEOUT_MS, DEFAULT_CONNECT_TIMEOUT_MS);
    this.askTimeoutMs = config.timeoutMs ?? DEFAULT_ASK_TIMEOUT_MS;
    const resolvedWs = config.WebSocket ?? (globalThis.WebSocket as unknown as WebSocketConstructorLike | undefined);
    if (typeof resolvedWs !== "function") {
      throw new OpenProgramError(
        "No WebSocket implementation available; pass `WebSocket` in OpenProgramClientOptions or use Node 22+.",
        { code: "missing_websocket" },
      );
    }
    this.wsImpl = resolvedWs;
    this.protocols = config.protocols;
    this.reconnectEnabled = config.reconnect?.enabled ?? true;
    this.maxReconnectAttempts = Math.max(0, config.reconnect?.maxAttempts ?? DEFAULT_RECONNECT_MAX_ATTEMPTS);
    this.reconnectBaseDelayMs = Math.max(0, config.reconnect?.baseDelayMs ?? DEFAULT_RECONNECT_BASE_DELAY_MS);
    this.reconnectMaxDelayMs = Math.max(
      this.reconnectBaseDelayMs,
      config.reconnect?.maxDelayMs ?? DEFAULT_RECONNECT_MAX_DELAY_MS,
    );
    this.sleepFn = config.reconnect?.sleep ?? defaultSleep;
  }

  get server(): ServerIdentity | undefined {
    return this._server ? { ...this._server, capabilities: [...this._server.capabilities] } : undefined;
  }

  get capabilities(): ReadonlySet<string> {
    return this._capabilities;
  }

  get lastSeq(): number {
    return this._lastSeq;
  }

  get isOpen(): boolean {
    return this.ws !== null && this.ws.readyState === WS_OPEN && !this.closing;
  }

  onReconnected(callback: () => void): () => void {
    this.reconnectCallbacks.add(callback);
    return () => {
      this.reconnectCallbacks.delete(callback);
    };
  }

  async connect(signal?: AbortSignal): Promise<void> {
    if (signal?.aborted) {
      throw createAbortError(signal.reason);
    }
    if (this.isOpen) {
      return;
    }

    const startCloseGen = this.closeGen;

    if (this.reconnectPromise) {
      const ok = await raceWithSignal(this.reconnectPromise, signal);
      if (this.closeGen !== startCloseGen || this.closing) {
        throw (
          this.closedError ??
          new ConnectionError("Client closed the WebSocket connection", { code: "connection_lost" })
        );
      }
      if (ok && this.isOpen) {
        return;
      }
      throw (
        this.closedError ??
        new ConnectionError("WebSocket reconnect failed", { code: "connection_lost" })
      );
    }

    if (this.connectPromise) {
      await raceWithSignal(this.connectPromise, signal);
      if (this.closeGen !== startCloseGen || this.closing) {
        throw (
          this.closedError ??
          new ConnectionError("Client closed the WebSocket connection", { code: "connection_lost" })
        );
      }
      return;
    }

    this.closing = false;
    this.closedError = null;
    this.closeController = new AbortController();

    const shared = this.openAndHandshake(this.closeController.signal)
      .then(() => undefined)
      .finally(() => {
        if (this.connectPromise === shared) {
          this.connectPromise = null;
        }
      });
    // Prevent unhandled rejections if every caller aborts via its own signal before handshake settles.
    shared.catch(() => {});
    this.connectPromise = shared;

    await raceWithSignal(shared, signal);
    if (this.closeGen !== startCloseGen || this.closing) {
      throw (
        this.closedError ??
        new ConnectionError("Client closed the WebSocket connection", { code: "connection_lost" })
      );
    }
  }

  async send(command: Record<string, unknown>, signal?: AbortSignal): Promise<void> {
    if (signal?.aborted) {
      throw createAbortError(signal.reason);
    }
    if (!this.isOpen) {
      await this.connect(signal);
    }
    if (!this.ws || this.ws.readyState !== WS_OPEN) {
      throw this.closedError ?? new ConnectionError("WebSocket is not open", { code: "connection_lost" });
    }
    try {
      this.ws.send(JSON.stringify(command));
    } catch (err) {
      throw new ConnectionError(
        `Failed to send WebSocket frame: ${err instanceof Error ? err.message : String(err)}`,
        { code: "connection_lost", cause: err },
      );
    }
  }

  listen(wants: (frame: WireFrame) => boolean, options: { bound?: boolean } = {}): FrameSubscription {
    const listener: InternalListener = {
      bound: Boolean(options.bound),
      wants,
      queue: [],
      waiter: null,
    };
    if (this.closedError) {
      listener.queue.push(this.closedError);
    }
    this.listeners.add(listener);

    return {
      next: (nextOpts) => this.nextForListener(listener, nextOpts),
      unsubscribe: () => {
        this.listeners.delete(listener);
        if (listener.waiter) {
          const w = listener.waiter;
          listener.waiter = null;
          w.reject(new OpenProgramError("Listener unsubscribed", { code: "unsubscribed" }));
        }
      },
    };
  }

  async ask(
    command: Record<string, unknown>,
    matchesAnswer: (frame: WireFrame) => boolean,
    options: { timeoutMs?: number; signal?: AbortSignal } = {},
  ): Promise<WireFrame> {
    const action = typeof command.action === "string" ? command.action : "";
    const commandId = typeof command.command_id === "string" ? command.command_id : undefined;
    const requestId = typeof command.request_id === "string" ? command.request_id : undefined;
    const sessionId = typeof command.session_id === "string" ? command.session_id : undefined;

    const isForbidden = (frame: WireFrame): boolean => {
      if (frame.type !== "error" || frame.error !== "forbidden" || "data" in frame) {
        return false;
      }
      if (frame.action !== action) {
        return false;
      }
      if (frame.request_id !== undefined && frame.request_id !== requestId) {
        return false;
      }
      if (frame.session_id !== undefined && frame.session_id !== sessionId) {
        return false;
      }
      return true;
    };

    const isActionError = (frame: WireFrame): boolean => {
      if (frame.type !== "action_error" && frame.type !== "operation_error") {
        return false;
      }
      const data = asRecord(frame.data);
      if (commandId && data.command_id !== commandId) {
        return false;
      }
      if (data.session_id && sessionId && data.session_id !== sessionId) {
        return false;
      }
      return data.action === action || (frame.type === "action_error" && !data.action);
    };

    await this.connect(options.signal);
    const sub = this.listen(
      (frame) => isForbidden(frame) || isActionError(frame) || matchesAnswer(frame),
      { bound: true },
    );

    const timeoutMs = options.timeoutMs ?? this.askTimeoutMs;
    try {
      await this.send(command, options.signal);
      const frame = await sub.next({ timeoutMs, signal: options.signal });

      if (isForbidden(frame)) {
        throw new AuthError(`This access does not cover ${action}`, {
          status: 403,
          code: "forbidden",
          payload: frame,
        });
      }
      if (frame.type === "action_error" || frame.type === "operation_error") {
        const data = asRecord(frame.data);
        const msg =
          typeof data.message === "string" && data.message
            ? data.message
            : `The Worker refused ${action}`;
        const code = typeof data.code === "string" ? data.code : undefined;
        throw new OpenProgramError(msg, { code, payload: data });
      }
      return frame;
    } finally {
      sub.unsubscribe();
    }
  }

  close(): void {
    this.closing = true;
    this.closeGen += 1;
    const err = new ConnectionError("Client closed the WebSocket connection", { code: "connection_lost" });
    this.closedError = err;
    this.closeController.abort(err);
    this.fragments.clear();
    if (this.detachActiveSocket) {
      this.detachActiveSocket();
      this.detachActiveSocket = null;
    }
    if (this.ws) {
      try {
        this.ws.close(1000, "client close");
      } catch {
        // Ignore close errors on already-closed sockets.
      }
      this.ws = null;
    }
    for (const listener of [...this.listeners]) {
      this.pushToListener(listener, err);
    }
  }

  private buildHandshakeHeaders(): Record<string, string> {
    const dedup = new Map<string, [string, string]>();
    for (const [key, value] of Object.entries(this.defaultHeaders)) {
      dedup.set(key.toLowerCase(), [key, value]);
    }
    if (this.token) {
      dedup.set("authorization", ["Authorization", `Bearer ${this.token}`]);
      dedup.set("origin", ["Origin", new URL(this.baseUrl).origin]);
    }
    const headers: Record<string, string> = {};
    for (const [canonicalKey, value] of dedup.values()) {
      headers[canonicalKey] = value;
    }
    return headers;
  }

  private openAndHandshake(signal?: AbortSignal): Promise<WebSocketLike> {
    return new Promise((resolve, reject) => {
      if (signal?.aborted) {
        reject(createAbortError(signal.reason));
        return;
      }

      const headers = this.buildHandshakeHeaders();
      let ws: WebSocketLike;
      try {
        ws = instantiateWebSocket(this.wsImpl, this.wsUrl, {
          headers,
          protocols: this.protocols,
        });
      } catch (err) {
        reject(
          new ConnectionError(
            `Cannot open WebSocket to ${this.wsUrl}: ${err instanceof Error ? err.message : String(err)}`,
            { cause: err },
          ),
        );
        return;
      }

      let settled = false;
      let opened = false;
      let errorFallbackTimer: ReturnType<typeof setTimeout> | undefined;
      const bufferedFrames: WireFrame[] = [];

      const onAbort = (): void => {
        finishError(createAbortError(signal?.reason));
      };

      const timer = setTimeout(() => {
        finishError(
          new TimeoutError(
            opened
              ? `Timed out waiting for Worker readiness frame after ${this.connectTimeoutMs}ms`
              : `Timed out connecting to WebSocket at ${this.wsUrl} after ${this.connectTimeoutMs}ms`,
          ),
        );
      }, this.connectTimeoutMs);

      const cleanupHandshake = (): void => {
        clearTimeout(timer);
        if (errorFallbackTimer !== undefined) {
          clearTimeout(errorFallbackTimer);
          errorFallbackTimer = undefined;
        }
        signal?.removeEventListener("abort", onAbort);
        ws.removeEventListener("open", onOpen);
        ws.removeEventListener("message", onHandshakeMessage);
        ws.removeEventListener("error", onHandshakeError);
        ws.removeEventListener("close", onHandshakeClose);
      };

      const finishError = (err: Error): void => {
        if (settled) {
          return;
        }
        settled = true;
        cleanupHandshake();
        try {
          ws.close();
        } catch {
          // Ignore close failure.
        }
        reject(err);
      };

      const finishSuccess = (readyFrame: WireFrame | null): void => {
        if (settled) {
          return;
        }
        settled = true;
        cleanupHandshake();
        if (this.closing) {
          try {
            ws.close(1000, "client close");
          } catch {
            // Ignore close failure.
          }
          reject(
            this.closedError ??
              new ConnectionError("Client closed the WebSocket connection", { code: "connection_lost" }),
          );
          return;
        }
        // Assign active socket & server metadata synchronously BEFORE attaching
        // live listeners and dispatching buffered frames, so an immediate frame
        // or close event emitted right after `worker_capabilities` is never dropped.
        this.ws = ws;
        this.closedError = null;
        if (readyFrame) {
          this.noteServer(readyFrame);
        }
        const detach = this.attachLiveListeners(ws);
        this.detachActiveSocket = detach;
        for (const frame of bufferedFrames) {
          this.dispatchFrame(frame);
        }
        resolve(ws);
      };

      const onOpen = (): void => {
        opened = true;
      };

      const onHandshakeMessage = (event: WebSocketMessageEventLike): void => {
        const frame = this.parseRawMessage(event.data);
        if (!frame) {
          return;
        }
        if (frame.type === READY_FRAME_TYPE) {
          finishSuccess(frame);
          return;
        }
        bufferedFrames.push(frame);
      };

      const onHandshakeError = (event: unknown): void => {
        if (!opened) {
          const errMsg = extractErrorMessage(event);
          if (errMsg && (errMsg.includes("401") || errMsg.includes("403"))) {
            finishError(
              new AuthError(`Worker refused WebSocket credentials: ${errMsg}`, {
                status: errMsg.includes("403") ? 403 : 401,
              }),
            );
            return;
          }
          // Node's built-in undici WebSocket emits `error` without `close` on
          // non-101 upgrade rejections. Allow a brief tick for any `close` event
          // carrying an explicit close code before failing cleanly.
          if (errorFallbackTimer === undefined) {
            errorFallbackTimer = setTimeout(() => {
              finishError(
                new ConnectionError(
                  `Cannot connect to OpenProgram Worker at ${this.wsUrl}${errMsg ? `: ${errMsg}` : ""}`,
                  { code: "connection_error" },
                ),
              );
            }, 25);
          }
        }
      };

      const onHandshakeClose = (event: WebSocketCloseEventLike): void => {
        const code = typeof event.code === "number" ? event.code : 0;
        const reason = typeof event.reason === "string" && event.reason ? event.reason : "";
        if (AUTH_CLOSE_CODES.has(code)) {
          finishError(
            new AuthError(
              reason || `Worker rejected WebSocket authentication (close code ${code})`,
              { status: code === 4403 ? 403 : 401, code: "unauthorized" },
            ),
          );
          return;
        }
        finishError(
          new ConnectionError(
            opened
              ? `Worker closed WebSocket before readiness handshake (code ${code}${reason ? `: ${reason}` : ""})`
              : `Cannot connect to OpenProgram Worker at ${this.wsUrl} (code ${code}${reason ? `: ${reason}` : ""})`,
            { code: "connection_error" },
          ),
        );
      };

      signal?.addEventListener("abort", onAbort, { once: true });
      ws.addEventListener("open", onOpen);
      ws.addEventListener("message", onHandshakeMessage);
      ws.addEventListener("error", onHandshakeError);
      ws.addEventListener("close", onHandshakeClose);
    });
  }

  private attachLiveListeners(ws: WebSocketLike): () => void {
    const onMessage = (event: WebSocketMessageEventLike): void => {
      if (this.ws !== ws || this.closing) {
        return;
      }
      const frame = this.parseRawMessage(event.data);
      if (frame) {
        this.dispatchFrame(frame);
      }
    };

    const onError = (): void => {
      // Errors are always followed by `close` on compliant WebSockets.
    };

    const onClose = (event: WebSocketCloseEventLike): void => {
      if (this.ws !== ws) {
        return;
      }
      detach();
      this.ws = null;
      this.detachActiveSocket = null;
      this.fragments.clear();

      if (this.closing) {
        return;
      }

      const code = typeof event.code === "number" ? event.code : 0;
      const reason = typeof event.reason === "string" ? event.reason : "";

      if (AUTH_CLOSE_CODES.has(code)) {
        const authErr = new AuthError(
          reason || `Worker closed WebSocket with auth failure (code ${code})`,
          { status: code === 4403 ? 403 : 401, code: "unauthorized" },
        );
        this.closedError = authErr;
        for (const listener of [...this.listeners]) {
          this.pushToListener(listener, authErr);
        }
        return;
      }

      const lostErr = new ConnectionError(
        `Worker closed the WebSocket connection (code ${code}${reason ? `: ${reason}` : ""})`,
        { code: "connection_lost" },
      );

      // Bound listeners (private request/response waits like `ask()`) cannot
      // assume their write reached the old socket and fail immediately.
      for (const listener of [...this.listeners]) {
        if (listener.bound) {
          this.pushToListener(listener, lostErr);
        }
      }

      if (!this.reconnectEnabled || this.maxReconnectAttempts <= 0) {
        this.closedError = lostErr;
        for (const listener of [...this.listeners]) {
          if (!listener.bound) {
            this.pushToListener(listener, lostErr);
          }
        }
        return;
      }

      void this.runBoundedReconnect(lostErr);
    };

    const detach = (): void => {
      ws.removeEventListener("message", onMessage);
      ws.removeEventListener("error", onError);
      ws.removeEventListener("close", onClose);
    };

    ws.addEventListener("message", onMessage);
    ws.addEventListener("error", onError);
    ws.addEventListener("close", onClose);
    return detach;
  }

  private runBoundedReconnect(initialError: ConnectionError): Promise<boolean> {
    if (this.reconnectPromise) {
      return this.reconnectPromise;
    }
    this.reconnectPromise = (async (): Promise<boolean> => {
      let lastError: OpenProgramError = initialError;
      for (let attempt = 0; attempt < this.maxReconnectAttempts; attempt++) {
        if (this.closing) {
          return false;
        }
        const delay = Math.min(
          this.reconnectBaseDelayMs * Math.pow(2, attempt),
          this.reconnectMaxDelayMs,
        );
        try {
          await this.sleepFn(delay, this.closeController.signal);
        } catch {
          return false;
        }
        if (this.closing) {
          return false;
        }
        try {
          const ws = await this.openAndHandshake(this.closeController.signal);
          if (this.closing || this.ws !== ws) {
            return false;
          }
          if (this._lastSeq > 0) {
            try {
              ws.send(JSON.stringify({ action: "replay_frames", after_seq: this._lastSeq }));
            } catch {
              // If replay send fails immediately, next close cycle will handle it.
            }
          }
          for (const cb of [...this.reconnectCallbacks]) {
            try {
              cb();
            } catch {
              // Callback errors must not disrupt reconnect.
            }
          }
          return true;
        } catch (err) {
          if (err instanceof AuthError) {
            lastError = err;
            break;
          }
          lastError =
            err instanceof OpenProgramError
              ? err
              : new ConnectionError(err instanceof Error ? err.message : String(err), {
                  code: "connection_lost",
                  cause: err,
                });
        }
      }

      const finalErr =
        lastError instanceof AuthError
          ? lastError
          : new ConnectionError(
              `Reconnect failed after ${this.maxReconnectAttempts} attempt(s): ${lastError.message}`,
              { code: "connection_lost", cause: lastError },
            );
      this.closedError = finalErr;
      for (const listener of [...this.listeners]) {
        this.pushToListener(listener, finalErr);
      }
      return false;
    })().finally(() => {
      this.reconnectPromise = null;
    });

    return this.reconnectPromise;
  }

  private parseRawMessage(raw: unknown): WireFrame | null {
    if (typeof raw !== "string") {
      return null;
    }
    let parsed: unknown;
    try {
      parsed = JSON.parse(raw);
    } catch {
      return null;
    }
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      return null;
    }
    return this.fragments.decode(parsed as WireFrame);
  }

  private trackSeq(frame: WireFrame): void {
    const seq = typeof frame.seq === "number" ? frame.seq : typeof frame.replay_seq === "number" ? frame.replay_seq : null;
    if (seq !== null && Number.isInteger(seq) && seq > this._lastSeq) {
      this._lastSeq = seq;
      return;
    }
    if (frame.type === "frames_replayed") {
      const data = asRecord(frame.data);
      const latest = data.latest_seq;
      if (typeof latest === "number" && Number.isInteger(latest)) {
        if (data.truncated === true || latest > this._lastSeq) {
          this._lastSeq = latest;
        }
      }
    }
  }

  private noteServer(frame: WireFrame): void {
    const serverObj = asRecord(frame.server);
    const dataObj = asRecord(frame.data);
    const caps = new Set<string>();
    for (const [name, enabled] of Object.entries(dataObj)) {
      if (enabled === true) {
        caps.add(name);
      }
    }
    if (Array.isArray(serverObj.capabilities)) {
      for (const cap of serverObj.capabilities) {
        if (typeof cap === "string") {
          caps.add(cap);
        }
      }
    }
    this._capabilities = caps;
    if (typeof serverObj.name === "string") {
      this._server = {
        name: serverObj.name,
        version: typeof serverObj.version === "string" ? serverObj.version : "",
        protocol: typeof serverObj.protocol === "number" ? serverObj.protocol : 0,
        capabilities: [...caps],
        host:
          serverObj.host && typeof serverObj.host === "object"
            ? (serverObj.host as ServerIdentity["host"])
            : undefined,
      };
    }
  }

  private dispatchFrame(frame: WireFrame): void {
    if (frame.type === "frames_replayed") {
      this.dispatchReplayedFrames(frame);
      this.deliverToListeners(frame);
      return;
    }
    this.trackSeq(frame);
    if (frame.type === READY_FRAME_TYPE) {
      this.noteServer(frame);
    }
    this.deliverToListeners(frame);
  }

  private dispatchReplayedFrames(envelope: WireFrame): void {
    const prevLastSeq = this._lastSeq;
    const data = asRecord(envelope.data);
    const rawEntries = Array.isArray(data.frames) ? data.frames : [];

    const indexed = rawEntries
      .map((item, idx) => {
        const rec = asRecord(item);
        const seq = typeof rec.seq === "number" && Number.isInteger(rec.seq) ? rec.seq : null;
        return { idx, seq, payload: rec.payload };
      })
      .sort((a, b) => {
        if (a.seq !== null && b.seq !== null) {
          return a.seq - b.seq || a.idx - b.idx;
        }
        return a.idx - b.idx;
      });

    for (const entry of indexed) {
      if (entry.seq !== null && entry.seq <= prevLastSeq) {
        continue;
      }
      let inner: WireFrame | null = null;
      if (typeof entry.payload === "string") {
        inner = this.parseRawMessage(entry.payload);
      } else if (entry.payload && typeof entry.payload === "object" && !Array.isArray(entry.payload)) {
        inner = this.fragments.decode(entry.payload as WireFrame);
      }
      if (!inner || inner.type === "frames_replayed") {
        continue;
      }
      const withSeq =
        entry.seq !== null && inner.seq === undefined ? { ...inner, seq: entry.seq } : inner;
      this.dispatchFrame(withSeq);
    }

    // Advance sequence cursor to latest_seq after unpacking replayed frames.
    this.trackSeq(envelope);
  }

  private deliverToListeners(frame: WireFrame): void {
    for (const listener of [...this.listeners]) {
      let wanted = false;
      try {
        wanted = listener.wants(frame);
      } catch {
        wanted = false;
      }
      if (wanted) {
        this.pushToListener(listener, frame);
      }
    }
  }

  private pushToListener(listener: InternalListener, item: WireFrame | OpenProgramError): void {
    if (listener.waiter) {
      const w = listener.waiter;
      listener.waiter = null;
      if (item instanceof OpenProgramError) {
        w.reject(item);
      } else {
        w.resolve(item);
      }
      return;
    }
    listener.queue.push(item);
  }

  private nextForListener(
    listener: InternalListener,
    options: { timeoutMs?: number; signal?: AbortSignal } = {},
  ): Promise<WireFrame> {
    if (options.signal?.aborted) {
      return Promise.reject(createAbortError(options.signal.reason));
    }
    if (listener.queue.length > 0) {
      const item = listener.queue.shift()!;
      if (item instanceof OpenProgramError) {
        // Keep terminal error sticky on subsequent reads.
        listener.queue.unshift(item);
        return Promise.reject(item);
      }
      return Promise.resolve(item);
    }

    return new Promise<WireFrame>((resolve, reject) => {
      let timer: ReturnType<typeof setTimeout> | undefined;

      const cleanup = (): void => {
        if (timer !== undefined) {
          clearTimeout(timer);
          timer = undefined;
        }
        options.signal?.removeEventListener("abort", onAbort);
      };

      const onAbort = (): void => {
        if (listener.waiter) {
          listener.waiter = null;
        }
        cleanup();
        reject(createAbortError(options.signal?.reason));
      };

      if (options.timeoutMs !== undefined && Number.isFinite(options.timeoutMs) && options.timeoutMs > 0) {
        timer = setTimeout(() => {
          if (listener.waiter) {
            listener.waiter = null;
          }
          cleanup();
          reject(new TimeoutError(`Timed out waiting for WebSocket frame after ${options.timeoutMs}ms`));
        }, options.timeoutMs);
      }

      options.signal?.addEventListener("abort", onAbort, { once: true });

      listener.waiter = {
        resolve: (frame) => {
          cleanup();
          resolve(frame);
        },
        reject: (err) => {
          cleanup();
          reject(err);
        },
      };
    });
  }
}

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

function extractErrorMessage(event: unknown): string {
  if (!event || typeof event !== "object") {
    return "";
  }
  const rec = event as Record<string, unknown>;
  if (typeof rec.message === "string") {
    return rec.message;
  }
  if (rec.error instanceof Error) {
    return rec.error.message;
  }
  return "";
}
