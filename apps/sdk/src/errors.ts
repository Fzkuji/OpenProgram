/**
 * Typed error hierarchy for the OpenProgram TypeScript SDK.
 *
 * Every SDK error extends {@link OpenProgramError}, mirroring
 * `openprogram.interfaces.sdk.errors`, so callers can either catch the base
 * class or branch on specific transport / protocol subclasses and error codes.
 */

export interface OpenProgramErrorOptions {
  code?: string;
  status?: number;
  payload?: unknown;
  cause?: unknown;
}

export class OpenProgramError extends Error {
  readonly code?: string;
  readonly status?: number;
  readonly payload?: unknown;

  constructor(message: string, options: OpenProgramErrorOptions = {}) {
    super(message, options.cause !== undefined ? { cause: options.cause } : undefined);
    this.name = new.target.name;
    this.code = options.code;
    this.status = options.status;
    this.payload = options.payload;
    Object.setPrototypeOf(this, new.target.prototype);
  }
}

/** The Worker refused the credential or access scope (HTTP 401/403 or WS forbidden). */
export class AuthError extends OpenProgramError {
  constructor(message: string, options: OpenProgramErrorOptions = {}) {
    super(message, {
      code: options.code ?? (options.status === 403 ? "forbidden" : "unauthorized"),
      status: options.status,
      payload: options.payload,
      cause: options.cause,
    });
  }
}

/** The requested session, agent, approval, memory, or workflow was not found (HTTP 404). */
export class NotFoundError extends OpenProgramError {
  constructor(message: string, options: OpenProgramErrorOptions = {}) {
    super(message, {
      code: options.code ?? "not_found",
      status: options.status ?? 404,
      payload: options.payload,
      cause: options.cause,
    });
  }
}

export interface RateLimitErrorOptions extends OpenProgramErrorOptions {
  retryAfterMs?: number;
}

/** The Worker rate-limited the request (HTTP 429). */
export class RateLimitError extends OpenProgramError {
  readonly retryAfterMs?: number;

  constructor(message: string, options: RateLimitErrorOptions = {}) {
    super(message, {
      code: options.code ?? "rate_limited",
      status: options.status ?? 429,
      payload: options.payload,
      cause: options.cause,
    });
    this.retryAfterMs = options.retryAfterMs;
  }
}

/** An HTTP request, WebSocket handshake, or turn exceeded its deadline. */
export class TimeoutError extends OpenProgramError {
  constructor(message: string, options: OpenProgramErrorOptions = {}) {
    super(message, {
      code: options.code ?? "timeout",
      status: options.status,
      payload: options.payload,
      cause: options.cause,
    });
  }
}

export interface ConnectionErrorOptions extends OpenProgramErrorOptions {
  executionId?: string;
}

/** Network failure or dropped WebSocket connection to the Worker. */
export class ConnectionError extends OpenProgramError {
  readonly executionId?: string;

  constructor(message: string, options: ConnectionErrorOptions = {}) {
    super(message, {
      code: options.code ?? "connection_error",
      status: options.status,
      payload: options.payload,
      cause: options.cause,
    });
    this.executionId = options.executionId;
  }
}

/** The Worker refused to admit a turn (session busy, malformed request, no enabled model). */
export class TurnRefusedError extends OpenProgramError {
  constructor(message: string, options: OpenProgramErrorOptions = {}) {
    super(message, {
      code: options.code ?? "turn_refused",
      status: options.status,
      payload: options.payload,
      cause: options.cause,
    });
  }
}

export interface TurnFailedErrorOptions extends OpenProgramErrorOptions {
  reason?: string | null;
  retryable?: boolean | null;
  kind?: string | null;
  issues?: readonly unknown[];
}

/** A turn started on the Worker and ended in failure. */
export class TurnFailedError extends OpenProgramError {
  readonly reason?: string | null;
  readonly retryable?: boolean | null;
  readonly kind?: string | null;
  readonly issues: readonly unknown[];

  constructor(message: string, options: TurnFailedErrorOptions = {}) {
    super(message, {
      code: options.code ?? "turn_failed",
      status: options.status,
      payload: options.payload,
      cause: options.cause,
    });
    this.reason = options.reason;
    this.retryable = options.retryable;
    this.kind = options.kind;
    this.issues = options.issues ? [...options.issues] : [];
  }
}

/** The Worker rejected an `execution.command` control request (cancel, steer, wait answer). */
export class CommandRejectedError extends OpenProgramError {
  constructor(message: string, options: OpenProgramErrorOptions = {}) {
    super(message, {
      code: options.code ?? "command_rejected",
      status: options.status,
      payload: options.payload,
      cause: options.cause,
    });
  }
}

/** Parse a `Retry-After` HTTP header or JSON payload hint into milliseconds. */
export function parseRetryAfterMs(
  retryAfterHeader: string | null | undefined,
  payload?: unknown,
): number | undefined {
  if (payload && typeof payload === "object") {
    const obj = payload as Record<string, unknown>;
    if (typeof obj.retry_after_ms === "number" && Number.isFinite(obj.retry_after_ms)) {
      return Math.max(0, obj.retry_after_ms);
    }
    if (typeof obj.retry_after_s === "number" && Number.isFinite(obj.retry_after_s)) {
      return Math.max(0, Math.round(obj.retry_after_s * 1000));
    }
  }
  if (!retryAfterHeader) {
    return undefined;
  }
  const trimmed = retryAfterHeader.trim();
  if (!trimmed) {
    return undefined;
  }
  const asSeconds = Number(trimmed);
  if (Number.isFinite(asSeconds) && asSeconds >= 0) {
    return Math.round(asSeconds * 1000);
  }
  const asDate = Date.parse(trimmed);
  if (!Number.isNaN(asDate)) {
    return Math.max(0, asDate - Date.now());
  }
  return undefined;
}

/** Convert a non-2xx HTTP response into the matching typed SDK error. */
export function httpErrorFromStatus(
  status: number,
  payload: unknown,
  retryAfterHeader?: string | null,
): OpenProgramError {
  const obj = payload && typeof payload === "object" ? (payload as Record<string, unknown>) : undefined;
  const rawMessage =
    (typeof obj?.message === "string" && obj.message) ||
    (typeof obj?.error === "string" && obj.error) ||
    (typeof obj?.detail === "string" && obj.detail) ||
    `HTTP ${status}`;
  const code = typeof obj?.code === "string" ? obj.code : undefined;

  if (status === 401 || status === 403) {
    return new AuthError(rawMessage, {
      status,
      code: code ?? (status === 403 ? "forbidden" : "unauthorized"),
      payload,
    });
  }
  if (status === 404) {
    return new NotFoundError(rawMessage, {
      status,
      code: code ?? "not_found",
      payload,
    });
  }
  if (status === 429) {
    return new RateLimitError(rawMessage, {
      status,
      code: code ?? "rate_limited",
      retryAfterMs: parseRetryAfterMs(retryAfterHeader, payload),
      payload,
    });
  }
  return new OpenProgramError(rawMessage, {
    status,
    code,
    payload,
  });
}
