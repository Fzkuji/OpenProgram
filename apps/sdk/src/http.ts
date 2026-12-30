/**
 * Zero-dependency HTTP & Server-Sent Events transport built on standard Web `fetch`.
 */

import {
  ConnectionError,
  OpenProgramError,
  TimeoutError,
  httpErrorFromStatus,
} from "./errors.js";
import type { FetchLike, RequestOptions, WorkflowSseEvent } from "./types.js";

export const DEFAULT_BASE_URL = "http://127.0.0.1:18100";
export const DEFAULT_TIMEOUT_MS = 30_000;
const DEFAULT_MAX_SSE_FRAME_BYTES = 1_048_576;

export interface HttpTransportConfig {
  baseUrl?: string;
  token?: string;
  timeoutMs?: number;
  headers?: Record<string, string>;
  fetch?: FetchLike;
}

export interface HttpRequestInit extends RequestOptions {
  method: "GET" | "POST" | "PUT" | "PATCH" | "DELETE";
  path: string;
  query?: Record<string, string | number | boolean | undefined | null>;
  body?: unknown;
  accept?: string;
}

export interface SseStreamInit extends RequestOptions {
  path: string;
  query?: Array<[string, string]>;
  lastEventId?: string | number;
  maxFrameBytes?: number;
}

export function normalizeBaseUrl(raw?: string): string {
  const input = (raw ?? DEFAULT_BASE_URL).trim();
  let parsed: URL;
  try {
    parsed = new URL(input);
  } catch (err) {
    throw new OpenProgramError(`Invalid baseUrl: ${input}`, {
      code: "invalid_base_url",
      cause: err,
    });
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    throw new OpenProgramError(
      `Unsupported baseUrl protocol "${parsed.protocol}"; expected http: or https:`,
      { code: "invalid_base_url" },
    );
  }
  if (parsed.search || parsed.hash) {
    throw new OpenProgramError(
      `Invalid baseUrl "${input}": query string and hash fragment are not allowed`,
      { code: "invalid_base_url" },
    );
  }
  return input.replace(/\/+$/, "");
}

export function createAbortError(reason?: unknown): Error {
  if (reason instanceof Error) {
    return reason;
  }
  const message = typeof reason === "string" && reason ? reason : "The operation was aborted";
  return new OpenProgramError(message, { code: "aborted", cause: reason });
}

interface CombinedSignal {
  signal: AbortSignal;
  didTimeout: () => boolean;
  cleanup: () => void;
}

export function combineSignals(
  timeoutMs: number | undefined,
  externalSignal: AbortSignal | undefined,
): CombinedSignal {
  const controller = new AbortController();
  let timedOut = false;
  let timer: ReturnType<typeof setTimeout> | undefined;

  const onExternalAbort = (): void => {
    controller.abort(externalSignal?.reason);
  };

  if (externalSignal) {
    if (externalSignal.aborted) {
      controller.abort(externalSignal.reason);
    } else {
      externalSignal.addEventListener("abort", onExternalAbort, { once: true });
    }
  }

  if (timeoutMs !== undefined && Number.isFinite(timeoutMs) && timeoutMs > 0 && !controller.signal.aborted) {
    timer = setTimeout(() => {
      timedOut = true;
      controller.abort(new TimeoutError(`Request timed out after ${timeoutMs}ms`));
    }, timeoutMs);
  }

  const cleanup = (): void => {
    if (timer !== undefined) {
      clearTimeout(timer);
      timer = undefined;
    }
    if (externalSignal) {
      externalSignal.removeEventListener("abort", onExternalAbort);
    }
  };

  return {
    signal: controller.signal,
    didTimeout: () => timedOut,
    cleanup,
  };
}

export function encodePathSegment(value: string): string {
  return encodeURIComponent(value);
}

export class HttpTransport {
  readonly baseUrl: string;
  readonly token?: string;
  readonly timeoutMs: number;
  readonly defaultHeaders: Readonly<Record<string, string>>;
  private readonly fetchImpl: FetchLike;

  constructor(config: HttpTransportConfig = {}) {
    this.baseUrl = normalizeBaseUrl(config.baseUrl);
    this.token = config.token;
    this.timeoutMs = config.timeoutMs ?? DEFAULT_TIMEOUT_MS;
    this.defaultHeaders = { ...(config.headers ?? {}) };
    const resolvedFetch = config.fetch ?? globalThis.fetch;
    if (typeof resolvedFetch !== "function") {
      throw new OpenProgramError(
        "No fetch implementation available; pass `fetch` in OpenProgramClientOptions or use Node 20+.",
        { code: "missing_fetch" },
      );
    }
    this.fetchImpl = resolvedFetch.bind(globalThis);
  }

  buildHeaders(extra?: Record<string, string>, accept = "application/json", hasJsonBody = false): Headers {
    const headers = new Headers();
    headers.set("Accept", accept);
    for (const [key, value] of Object.entries(this.defaultHeaders)) {
      headers.set(key, value);
    }
    if (this.token) {
      headers.set("Authorization", `Bearer ${this.token}`);
    }
    if (hasJsonBody) {
      headers.set("Content-Type", "application/json");
    }
    if (extra) {
      for (const [key, value] of Object.entries(extra)) {
        headers.set(key, value);
      }
    }
    return headers;
  }

  buildUrl(
    path: string,
    query?: Record<string, string | number | boolean | undefined | null> | Array<[string, string]>,
  ): string {
    const normalizedPath = path.startsWith("/") ? path : `/${path}`;
    const url = new URL(`${this.baseUrl}${normalizedPath}`);
    if (Array.isArray(query)) {
      for (const [key, value] of query) {
        url.searchParams.append(key, value);
      }
    } else if (query) {
      for (const [key, value] of Object.entries(query)) {
        if (value === undefined || value === null) {
          continue;
        }
        url.searchParams.set(key, String(value));
      }
    }
    return url.toString();
  }

  async request<T = unknown>(init: HttpRequestInit): Promise<T> {
    if (init.signal?.aborted) {
      throw createAbortError(init.signal.reason);
    }
    const timeoutMs = init.timeoutMs ?? this.timeoutMs;
    const url = this.buildUrl(init.path, init.query);
    const hasBody = init.body !== undefined;
    const headers = this.buildHeaders(init.headers, init.accept ?? "application/json", hasBody);
    const combined = combineSignals(timeoutMs, init.signal);

    try {
      const response = await this.fetchImpl(url, {
        method: init.method,
        headers,
        body: hasBody ? JSON.stringify(init.body) : undefined,
        signal: combined.signal,
      });

      const contentType = (response.headers.get("content-type") ?? "").toLowerCase();
      const rawText = response.status === 204 ? "" : await response.text();
      const parsedPayload = parseResponseBody(rawText, contentType);

      if (!response.ok) {
        throw httpErrorFromStatus(
          response.status,
          parsedPayload,
          response.headers.get("retry-after"),
        );
      }

      return parsedPayload as T;
    } catch (err) {
      if (err instanceof OpenProgramError) {
        throw err;
      }
      if (combined.didTimeout()) {
        throw new TimeoutError(`HTTP ${init.method} ${init.path} timed out after ${timeoutMs}ms`, {
          cause: err,
        });
      }
      if (init.signal?.aborted) {
        throw createAbortError(init.signal.reason);
      }
      throw new ConnectionError(
        `Cannot reach OpenProgram Worker at ${this.baseUrl}: ${err instanceof Error ? err.message : String(err)}`,
        { cause: err },
      );
    } finally {
      combined.cleanup();
    }
  }

  async requestBytes(init: HttpRequestInit): Promise<Uint8Array> {
    if (init.signal?.aborted) {
      throw createAbortError(init.signal.reason);
    }
    const timeoutMs = init.timeoutMs ?? this.timeoutMs;
    const url = this.buildUrl(init.path, init.query);
    const hasBody = init.body !== undefined;
    const headers = this.buildHeaders(init.headers, init.accept ?? "*/*", hasBody);
    const combined = combineSignals(timeoutMs, init.signal);

    try {
      const response = await this.fetchImpl(url, {
        method: init.method,
        headers,
        body: hasBody ? JSON.stringify(init.body) : undefined,
        signal: combined.signal,
      });

      if (!response.ok) {
        const contentType = (response.headers.get("content-type") ?? "").toLowerCase();
        const rawText = await response.text();
        const parsedPayload = parseResponseBody(rawText, contentType);
        throw httpErrorFromStatus(
          response.status,
          parsedPayload,
          response.headers.get("retry-after"),
        );
      }

      return new Uint8Array(await response.arrayBuffer());
    } catch (err) {
      if (err instanceof OpenProgramError) {
        throw err;
      }
      if (combined.didTimeout()) {
        throw new TimeoutError(`HTTP ${init.method} ${init.path} timed out after ${timeoutMs}ms`, {
          cause: err,
        });
      }
      if (init.signal?.aborted) {
        throw createAbortError(init.signal.reason);
      }
      throw new ConnectionError(
        `Cannot reach OpenProgram Worker at ${this.baseUrl}: ${err instanceof Error ? err.message : String(err)}`,
        { cause: err },
      );
    } finally {
      combined.cleanup();
    }
  }

  async *streamSse(init: SseStreamInit): AsyncGenerator<WorkflowSseEvent, void, void> {
    if (init.signal?.aborted) {
      throw createAbortError(init.signal.reason);
    }
    const timeoutMs = init.timeoutMs;
    const url = this.buildUrl(init.path, init.query);
    const extraHeaders: Record<string, string> = { ...(init.headers ?? {}) };
    if (init.lastEventId !== undefined) {
      extraHeaders["Last-Event-ID"] = String(init.lastEventId);
    }
    const headers = this.buildHeaders(extraHeaders, "text/event-stream", false);
    const combined = combineSignals(timeoutMs, init.signal);
    const maxFrameBytes = Math.max(1024, init.maxFrameBytes ?? DEFAULT_MAX_SSE_FRAME_BYTES);

    let reader: ReadableStreamDefaultReader<Uint8Array> | undefined;
    try {
      const response = await this.fetchImpl(url, {
        method: "GET",
        headers,
        signal: combined.signal,
      });

      if (!response.ok) {
        const text = await response.text();
        const payload = parseResponseBody(text, (response.headers.get("content-type") ?? "").toLowerCase());
        throw httpErrorFromStatus(response.status, payload, response.headers.get("retry-after"));
      }
      if (!response.body) {
        return;
      }

      reader = response.body.getReader();
      const decoder = new TextDecoder("utf-8");
      const parser = new SseFrameParser(maxFrameBytes);
      let buffer = "";

      while (true) {
        const { done, value } = await reader.read();
        if (done) {
          break;
        }
        buffer += decoder.decode(value, { stream: true });
        let newlineIdx = buffer.indexOf("\n");
        while (newlineIdx !== -1) {
          const line = buffer.slice(0, newlineIdx);
          buffer = buffer.slice(newlineIdx + 1);
          const frame = parser.feed(line);
          if (frame) {
            yield frame;
          }
          newlineIdx = buffer.indexOf("\n");
        }
      }

      buffer += decoder.decode();
      if (buffer.length > 0) {
        const frame = parser.feed(buffer);
        if (frame) {
          yield frame;
        }
      }
      const tail = parser.flush();
      if (tail) {
        yield tail;
      }
    } catch (err) {
      if (err instanceof OpenProgramError) {
        throw err;
      }
      if (combined.didTimeout()) {
        throw new TimeoutError(`Event stream ${init.path} timed out after ${timeoutMs}ms`, {
          cause: err,
        });
      }
      if (init.signal?.aborted) {
        throw createAbortError(init.signal.reason);
      }
      throw new ConnectionError(
        `Event stream ${init.path} failed: ${err instanceof Error ? err.message : String(err)}`,
        { cause: err },
      );
    } finally {
      combined.cleanup();
      if (reader) {
        try {
          await reader.cancel();
        } catch {
          // Ignore cancellation error on already-closed stream.
        }
      }
    }
  }
}

function parseResponseBody(rawText: string, contentType: string): unknown {
  if (!rawText) {
    return undefined;
  }
  if (contentType.includes("x-ndjson") || (contentType && !contentType.includes("json"))) {
    return rawText;
  }
  try {
    return JSON.parse(rawText);
  } catch {
    return { error: rawText };
  }
}

class SseFrameParser {
  private readonly maxBytes: number;
  private id: string | null = null;
  private event = "message";
  private dataLines: string[] = [];
  private byteCount = 0;

  constructor(maxBytes: number) {
    this.maxBytes = maxBytes;
  }

  feed(rawLine: string): WorkflowSseEvent | null {
    const line = rawLine.endsWith("\r") ? rawLine.slice(0, -1) : rawLine;
    if (line === "") {
      return this.flush();
    }
    if (line.startsWith(":")) {
      return null;
    }
    this.byteCount += new TextEncoder().encode(line).byteLength;
    if (this.byteCount > this.maxBytes) {
      throw new OpenProgramError("Server-sent event exceeded maxFrameBytes", {
        status: 502,
        code: "sse_frame_too_large",
      });
    }
    const colon = line.indexOf(":");
    const field = colon === -1 ? line : line.slice(0, colon);
    let value = colon === -1 ? "" : line.slice(colon + 1);
    if (value.startsWith(" ")) {
      value = value.slice(1);
    }
    if (field === "id") {
      this.id = value.trim();
    } else if (field === "event" && value.trim()) {
      this.event = value.trim();
    } else if (field === "data") {
      this.dataLines.push(value);
    }
    return null;
  }

  flush(): WorkflowSseEvent | null {
    if (this.dataLines.length === 0 && this.id === null && this.event === "message") {
      this.byteCount = 0;
      return null;
    }
    const raw = this.dataLines.join("\n");
    let data: unknown = raw;
    if (raw) {
      try {
        data = JSON.parse(raw);
      } catch {
        data = raw;
      }
    }
    const frame: WorkflowSseEvent = {
      id: this.id,
      event: this.event,
      data,
    };
    this.id = null;
    this.event = "message";
    this.dataLines = [];
    this.byteCount = 0;
    return frame;
  }
}
