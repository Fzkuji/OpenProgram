/**
 * Turns / Chat resource — streaming `AsyncIterable<TurnEvent>` and `run()` over
 * the OpenProgram Worker WebSocket protocol, with approval/question round-trips,
 * `AbortSignal` cancellation, and bounded reconnect support.
 */

import {
  AuthError,
  CommandRejectedError,
  ConnectionError,
  OpenProgramError,
  TimeoutError,
  TurnFailedError,
  TurnRefusedError,
} from "../errors.js";
import type { HttpTransport } from "../http.js";
import { createAbortError, encodePathSegment } from "../http.js";
import type {
  ApprovalRequestEvent,
  ApprovalScope,
  QuestionEvent,
  ToolPreparingEvent,
  TurnEvent,
  TurnResult,
  TurnRunOptions,
  TurnStream,
  TurnStreamOptions,
  TurnToolCall,
  TurnUsage,
} from "../types.js";
import type { FrameSubscription, WireFrame, WorkerSocket } from "../ws.js";

const STOPPING_STATUSES = new Set(["cancelling", "cancelled"]);
const TERMINAL_STATUSES = new Set(["completed", "failed", "cancelled", "interrupted"]);
const CONFIRMED_COMMAND_STATUSES = new Set([
  "marked",
  "accepted",
  "applying",
  "applied",
  "already_terminal",
]);
const PROTECTED_FORM_KIND = "secure_input";
const END_GRACE_MS = 1_000;
const COMMAND_TIMEOUT_MS = 30_000;

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

function randomHex(length: number): string {
  if (typeof globalThis.crypto?.randomUUID === "function") {
    return globalThis.crypto.randomUUID().replace(/-/g, "").slice(0, length);
  }
  let out = "";
  while (out.length < length) {
    out += Math.random().toString(16).slice(2);
  }
  return out.slice(0, length);
}

function newSessionId(): string {
  return `local_${randomHex(10)}`;
}

function parseArguments(value: unknown): unknown {
  if (typeof value === "string") {
    try {
      return JSON.parse(value);
    } catch {
      return value;
    }
  }
  return value;
}

function parseUsage(data: Record<string, unknown>): TurnUsage | undefined {
  const usage = data.usage;
  if (!usage || typeof usage !== "object" || Array.isArray(usage)) {
    return undefined;
  }
  const rec = usage as Record<string, unknown>;
  const count = (key: string): number => {
    const v = rec[key];
    return typeof v === "number" && Number.isInteger(v) ? v : 0;
  };
  return {
    inputTokens: count("input_tokens"),
    outputTokens: count("output_tokens"),
    cacheReadTokens: count("cache_read_tokens"),
    cacheWriteTokens: count("cache_write_tokens"),
    requests: count("provider_request_count"),
  };
}

function toToolPreparingEvent(
  sessionId: string,
  payload: Record<string, unknown>,
  raw: Record<string, unknown>,
): ToolPreparingEvent {
  return {
    type: "tool_preparing",
    sessionId,
    toolCallId: String(payload.tool_call_id ?? ""),
    tool: String(payload.tool ?? ""),
    phase: typeof payload.phase === "string" ? payload.phase : undefined,
    targetHint: typeof payload.target_hint === "string" ? payload.target_hint : undefined,
    bytes: typeof payload.bytes === "number" ? payload.bytes : undefined,
    lines: typeof payload.lines === "number" ? payload.lines : undefined,
    input: payload.input !== undefined ? parseArguments(payload.input) : undefined,
    raw,
  };
}

class AsyncEventQueue<T> {
  private readonly items: Array<{ kind: "value"; value: T } | { kind: "done" } | { kind: "error"; error: unknown }> =
    [];
  private waiter: {
    resolve: (result: IteratorResult<T>) => void;
    reject: (reason: unknown) => void;
  } | null = null;
  private closed = false;

  push(value: T): void {
    if (this.closed) {
      return;
    }
    if (this.waiter) {
      const w = this.waiter;
      this.waiter = null;
      w.resolve({ value, done: false });
      return;
    }
    this.items.push({ kind: "value", value });
  }

  finish(): void {
    if (this.closed) {
      return;
    }
    this.closed = true;
    if (this.waiter) {
      const w = this.waiter;
      this.waiter = null;
      w.resolve({ value: undefined as unknown as T, done: true });
      return;
    }
    this.items.push({ kind: "done" });
  }

  fail(error: unknown): void {
    if (this.closed) {
      return;
    }
    this.closed = true;
    if (this.waiter) {
      const w = this.waiter;
      this.waiter = null;
      w.reject(error);
      return;
    }
    this.items.push({ kind: "error", error });
  }

  next(): Promise<IteratorResult<T>> {
    if (this.items.length > 0) {
      const head = this.items.shift()!;
      if (head.kind === "value") {
        return Promise.resolve({ value: head.value, done: false });
      }
      if (head.kind === "done") {
        this.items.unshift(head);
        return Promise.resolve({ value: undefined as unknown as T, done: true });
      }
      this.items.unshift(head);
      return Promise.reject(head.error);
    }
    if (this.closed) {
      return Promise.resolve({ value: undefined as unknown as T, done: true });
    }
    return new Promise<IteratorResult<T>>((resolve, reject) => {
      this.waiter = { resolve, reject };
    });
  }
}

class LiveTurnStream implements TurnStream {
  readonly sessionId: string;
  readonly clientRequestId: string;

  private readonly socket: WorkerSocket;
  private readonly http: HttpTransport;
  private readonly command: Record<string, unknown>;
  private readonly signal?: AbortSignal;
  private readonly timeoutMs?: number;

  private _executionId: string | undefined;
  private _msgId: string | undefined;
  private _replyId: string | undefined;
  private _status: string | undefined;
  private _version: number | undefined;
  private _usage: TurnUsage | undefined;
  private readonly textParts: string[] = [];
  private readonly toolCalls = new Map<string, TurnToolCall>();
  private readonly seenWaits = new Set<string>();
  private readonly earlyFrames: WireFrame[] = [];

  private readonly queue = new AsyncEventQueue<TurnEvent>();
  private readonly internalAbort = new AbortController();
  private readonly donePromise: Promise<TurnResult>;
  private resolveDone!: (value: TurnResult) => void;
  private rejectDone!: (reason: unknown) => void;
  private settled = false;
  private chatSent = false;
  private cancelRequested = false;
  private stopSent = false;
  private stopPromise: Promise<void> | null = null;
  private subscription: FrameSubscription | null = null;
  private unsubReconnect: (() => void) | null = null;
  private endGraceTimer: ReturnType<typeof setTimeout> | undefined;
  private endReason: string | undefined;
  private snapshotContent: string | undefined;
  private snapshotRaw: Record<string, unknown> | undefined;
  private turnTimer: ReturnType<typeof setTimeout> | undefined;
  private removeSignalListener: (() => void) | null = null;
  private lastExecutionSeq = 0;

  constructor(
    socket: WorkerSocket,
    http: HttpTransport,
    sessionId: string,
    clientRequestId: string,
    command: Record<string, unknown>,
    options: { signal?: AbortSignal; timeoutMs?: number },
  ) {
    this.socket = socket;
    this.http = http;
    this.sessionId = sessionId;
    this.clientRequestId = clientRequestId;
    this.command = command;
    this.signal = options.signal;
    this.timeoutMs = options.timeoutMs;

    this.donePromise = new Promise<TurnResult>((resolve, reject) => {
      this.resolveDone = resolve;
      this.rejectDone = reject;
    });
    // Prevent unhandled rejection when callers consume via `for await` without calling `.result()`.
    this.donePromise.catch(() => {});

    void this.start();
  }

  get executionId(): string | undefined {
    return this._executionId;
  }

  get msgId(): string | undefined {
    return this._msgId;
  }

  get status(): string | undefined {
    return this._status;
  }

  result(): Promise<TurnResult> {
    return this.donePromise;
  }

  [Symbol.asyncIterator](): AsyncIterator<TurnEvent> {
    return {
      next: () => this.queue.next(),
      return: async () => {
        return { value: undefined as unknown as TurnEvent, done: true };
      },
    };
  }

  async cancel(): Promise<void> {
    this.cancelRequested = true;
    if (this.settled || (this._status && TERMINAL_STATUSES.has(this._status))) {
      return;
    }
    if (!this.chatSent) {
      const result = this.buildResult({}, "cancelled", "");
      this.queue.push({ type: "done", sessionId: this.sessionId, result, raw: {} });
      this.completeTerminal(result);
      return;
    }
    if (this.stopSent) {
      return;
    }
    if (this.stopPromise) {
      await this.stopPromise;
      return;
    }
    // Only dispatch & cache a stop command when we can actually address this turn
    // on the Worker. If called before handshake / admission without cancel_by_request,
    // leave `cancelRequested = true` so `start()` or `bindAdmission()` fires it.
    if (
      !this._executionId &&
      !(this.chatSent && this.socket.isOpen && this.socket.capabilities.has("cancel_by_request"))
    ) {
      return;
    }
    const promise = this.sendStop()
      .then(() => {
        this.stopSent = true;
      })
      .finally(() => {
        if (this.stopPromise === promise) {
          this.stopPromise = null;
        }
      });
    this.stopPromise = promise;
    await promise;
  }

  async steer(
    message: string,
    attachments?: Record<string, unknown>[],
  ): Promise<Record<string, unknown>> {
    if (!this._executionId) {
      throw new OpenProgramError("The Worker has not assigned an execution_id yet", {
        code: "not_admitted",
      });
    }
    const payload: Record<string, unknown> = { message };
    if (attachments && attachments.length > 0) {
      payload.attachments = attachments;
    }
    return this.sendExecutionCommand("execution.steer", payload);
  }

  async pause(): Promise<Record<string, unknown>> {
    if (!this._executionId) {
      throw new OpenProgramError("The Worker has not assigned an execution_id yet", {
        code: "not_admitted",
      });
    }
    return this.sendExecutionCommand("execution.pause", {});
  }

  async continueTurn(): Promise<Record<string, unknown>> {
    if (!this._executionId) {
      throw new OpenProgramError("The Worker has not assigned an execution_id yet", {
        code: "not_admitted",
      });
    }
    return this.sendExecutionCommand("execution.continue", {});
  }

  private async start(): Promise<void> {
    if (this.signal?.aborted) {
      this.failTerminal(createAbortError(this.signal.reason), true);
      return;
    }

    const onExternalAbort = (): void => {
      const abortErr = createAbortError(this.signal?.reason);
      // Best-effort server cancellation on abort without blocking caller wakeup.
      void this.cancel().catch(() => {});
      this.failTerminal(abortErr, true);
    };

    if (this.signal) {
      this.signal.addEventListener("abort", onExternalAbort, { once: true });
      this.removeSignalListener = () => {
        this.signal?.removeEventListener("abort", onExternalAbort);
      };
    }

    if (this.timeoutMs !== undefined && Number.isFinite(this.timeoutMs) && this.timeoutMs > 0) {
      this.turnTimer = setTimeout(() => {
        const timeoutErr = new TimeoutError(`Turn timed out after ${this.timeoutMs}ms`);
        void this.cancel().catch(() => {});
        this.failTerminal(timeoutErr, true);
      }, this.timeoutMs);
    }

    try {
      await this.socket.connect(this.internalAbort.signal);
      if (this.settled) {
        return;
      }
      if (this.cancelRequested) {
        const result = this.buildResult({}, "cancelled", "");
        this.queue.push({ type: "done", sessionId: this.sessionId, result, raw: {} });
        this.completeTerminal(result);
        return;
      }

      // Unbound subscription so bounded WebSocket reconnects can seamlessly
      // resume an admitted execution without killing the turn stream.
      this.subscription = this.socket.listen((frame) => this.wantsFrame(frame), { bound: false });
      this.unsubReconnect = this.socket.onReconnected(() => {
        if (this._executionId && !this.settled) {
          void this.replayAfterReconnect(this._executionId);
        }
      });

      this.chatSent = true;
      await this.socket.send(this.command, this.internalAbort.signal);
      if (this.cancelRequested && !this.stopSent && !this.settled) {
        void this.cancel().catch(() => {});
      }
      await this.pump();
    } catch (err) {
      if (this.settled) {
        return;
      }
      const wrapped =
        err instanceof ConnectionError
          ? new ConnectionError(err.message, {
              code: err.code,
              executionId: this._executionId ?? err.executionId,
              cause: err,
            })
          : err instanceof Error
            ? err
            : new OpenProgramError(String(err));
      this.failTerminal(wrapped, true);
    }
  }

  private async replayAfterReconnect(executionId: string): Promise<void> {
    try {
      const res = await this.http.request<Record<string, unknown>>({
        method: "GET",
        path: `/api/execution/${encodePathSegment(executionId)}/events`,
        query: {
          after_sequence: this.lastExecutionSeq,
          conversation_session_id: this.sessionId,
        },
        signal: this.internalAbort.signal,
      });
      if (this.settled || !res || typeof res !== "object") {
        return;
      }
      const cursor = asRecord(res.event_cursor);
      if (typeof cursor.next_sequence === "number" && cursor.next_sequence - 1 > this.lastExecutionSeq) {
        this.lastExecutionSeq = cursor.next_sequence - 1;
      }
      const snap = asRecord(res.snapshot);
      if ("content" in snap || "text" in snap) {
        this.snapshotContent = String(snap.content ?? snap.text ?? "");
        this.snapshotRaw = snap;
      }
      if (Object.keys(snap).length > 0) {
        this.observeExecution({ execution: { ...snap, execution_id: executionId } });
      }
      if (Array.isArray(res.events)) {
        for (const item of res.events) {
          if (this.settled) {
            return;
          }
          if (!item || typeof item !== "object") {
            continue;
          }
          const rec = item as Record<string, unknown>;
          if (typeof rec.sequence === "number" && rec.sequence > this.lastExecutionSeq) {
            this.lastExecutionSeq = rec.sequence;
          }
          const normalized = this.normalizeReplayEvent(rec, executionId);
          if (normalized) {
            this.handleFrame(normalized);
          }
        }
      }
      if (
        !this.settled &&
        this._status &&
        TERMINAL_STATUSES.has(this._status) &&
        this._status === "completed" &&
        this.snapshotContent !== undefined
      ) {
        const result = this.buildResult(this.snapshotRaw ?? snap, "completed", this.snapshotContent);
        this.queue.push({ type: "done", sessionId: this.sessionId, result, raw: this.snapshotRaw ?? snap });
        this.completeTerminal(result);
      }
    } catch {
      // Replay over HTTP is supplementary to WS `replay_frames`; ignore if endpoint is unavailable.
    }
  }

  private normalizeReplayEvent(rec: Record<string, unknown>, executionId: string): WireFrame | null {
    // Legacy / raw frame format
    if (rec.type === "stream_event") {
      return { type: "chat_response", data: rec };
    }
    if (typeof rec.type === "string") {
      return rec;
    }
    // Canonical Worker `public_event()` format: { sequence, execution_id, kind, payload, execution_version, command_id }
    if (typeof rec.kind !== "string") {
      return null;
    }
    const payload = asRecord(rec.payload);
    const kind = rec.kind;
    if (typeof payload.type === "string") {
      return payload.type === "stream_event" ? { type: "chat_response", data: payload } : payload;
    }
    if (kind === "question.asked" || kind === "wait.opened") {
      return {
        type: "question.asked",
        data: { session_id: this.sessionId, execution_id: executionId, ...payload },
      };
    }
    const status =
      typeof payload.to_status === "string"
        ? payload.to_status
        : typeof payload.status === "string"
          ? payload.status
          : undefined;
    if (status) {
      return {
        type: "execution.updated",
        execution: {
          execution_id: executionId,
          session_id: this.sessionId,
          status,
          status_version:
            typeof rec.execution_version === "number" ? rec.execution_version : this._version,
          reason_code: typeof payload.reason_code === "string" ? payload.reason_code : undefined,
        },
      };
    }
    return null;
  }

  private async pump(): Promise<void> {
    while (!this.settled && this.subscription) {
      let frame: WireFrame;
      try {
        frame = await this.subscription.next({ signal: this.internalAbort.signal });
      } catch (err) {
        if (this.settled) {
          return;
        }
        if (err instanceof ConnectionError) {
          this.failTerminal(
            new ConnectionError(err.message, {
              code: err.code ?? "connection_lost",
              executionId: this._executionId ?? err.executionId,
              cause: err,
            }),
            true,
          );
          return;
        }
        this.failTerminal(err instanceof Error ? err : new OpenProgramError(String(err)), true);
        return;
      }
      this.handleFrame(frame);
    }
  }

  private wantsFrame(frame: WireFrame): boolean {
    const kind = frame.type;
    const data = asRecord(frame.data);
    if (kind === "execution.updated" || kind === "execution.command.updated") {
      const execution = asRecord(frame.execution ?? data.execution);
      if (Object.keys(execution).length === 0) {
        return false;
      }
      const execSession = execution.session_id ?? this.sessionId;
      if (execSession !== this.sessionId) {
        return false;
      }
      return !this._executionId || execution.execution_id === this._executionId;
    }
    if (kind === "chat_ack") {
      return (
        data.client_request_id === this.clientRequestId && data.session_id === this.sessionId
      );
    }
    if (kind === "error" || kind === "action_error" || kind === "operation_error") {
      if (kind === "error" && frame.error === "forbidden" && !("data" in frame)) {
        return (
          frame.action === "chat" &&
          (frame.session_id === undefined || frame.session_id === this.sessionId) &&
          (frame.client_request_id === undefined || frame.client_request_id === this.clientRequestId)
        );
      }
      const matchesSession = data.session_id === undefined || data.session_id === this.sessionId;
      const matchesReq =
        data.client_request_id === undefined || data.client_request_id === this.clientRequestId;
      const matchesAction = data.action === undefined || data.action === "chat";
      return matchesSession && matchesReq && matchesAction;
    }
    if (kind === "tool_preparing") {
      return data.session_id === this.sessionId || frame.session_id === this.sessionId;
    }
    return (
      (kind === "question.asked" || kind === "chat_response") && data.session_id === this.sessionId
    );
  }

  private ownsChatData(data: Record<string, unknown>): boolean {
    if (data.session_id !== this.sessionId) {
      return false;
    }
    if (
      typeof data.status_version === "number" &&
      this._version !== undefined &&
      data.status_version < this._version
    ) {
      return false;
    }
    if (!this._executionId) {
      return data.client_request_id === this.clientRequestId;
    }
    if (data.client_request_id !== undefined && data.client_request_id !== this.clientRequestId) {
      return false;
    }
    if (data.execution_id !== undefined && data.execution_id !== this._executionId) {
      return false;
    }
    if (this._msgId && data.msg_id !== undefined && data.msg_id !== this._msgId) {
      return false;
    }
    if (this._replyId && data.assistant_msg_id !== undefined && data.assistant_msg_id !== this._replyId) {
      return false;
    }
    if (data.type === "tool_preparing" && !data.msg_id && !data.execution_id) {
      return true;
    }
    return (
      data.execution_id === this._executionId ||
      Boolean(this._msgId && data.msg_id === this._msgId) ||
      (!data.execution_id && !data.msg_id)
    );
  }

  private handleFrame(frame: WireFrame): void {
    if (this.settled) {
      return;
    }
    const kind = frame.type;
    const data = asRecord(frame.data);

    if (kind === "chat_ack") {
      if (!this._executionId && this.ownsChatData(data)) {
        this.bindAdmission(data);
      }
      return;
    }

    if (kind === "execution.updated" || kind === "execution.command.updated") {
      if (!this._executionId) {
        if (this.earlyFrames.length < 32) {
          this.earlyFrames.push(frame);
        }
      } else {
        this.observeExecution(frame);
      }
      return;
    }

    if (kind === "error" || kind === "action_error" || kind === "operation_error") {
      if (this._executionId) {
        return;
      }
      if (kind === "error" && frame.error === "forbidden" && !("data" in frame)) {
        const message =
          typeof frame.detail === "string" && frame.detail
            ? frame.detail
            : "This access does not cover chat";
        this.queue.push({
          type: "error",
          sessionId: this.sessionId,
          message,
          code: "forbidden",
          raw: frame,
        });
        this.failTerminal(new AuthError(message, { status: 403, code: "forbidden", payload: frame }), false);
        return;
      }
      const message =
        (typeof data.message === "string" && data.message) ||
        (typeof data.content === "string" && data.content) ||
        "The Worker refused the chat request";
      const code = typeof data.code === "string" ? data.code : undefined;
      this.queue.push({
        type: "error",
        sessionId: this.sessionId,
        message,
        code,
        raw: data,
      });
      this.failTerminal(new TurnRefusedError(message, { code, payload: data }), false);
      return;
    }

    if (kind === "question.asked") {
      this.handleQuestionAsked(data);
      return;
    }

    if (kind === "tool_preparing") {
      const payload = Object.keys(data).length > 0 ? data : frame;
      this.queue.push(toToolPreparingEvent(this.sessionId, payload, frame));
      return;
    }

    if (kind !== "chat_response") {
      return;
    }

    const what = data.type;
    if (!this._executionId && (data.msg_id || data.execution_id)) {
      if (
        what === "result" ||
        what === "stream_event" ||
        what === "tool_preparing" ||
        ((what === "cancelled" || what === "error") && !data.client_request_id)
      ) {
        if (this.earlyFrames.length < 32) {
          this.earlyFrames.push(frame);
        }
        return;
      }
    }

    if (!this.ownsChatData(data)) {
      return;
    }

    if (what === "stream_event") {
      this.handleStreamEvent(data);
      return;
    }

    if (what === "tool_preparing") {
      this.queue.push(toToolPreparingEvent(this.sessionId, data, data));
      return;
    }

    if (what === "follow_up_question") {
      const id = String(data.question_id ?? "");
      const questionEvent: QuestionEvent = {
        type: "question",
        sessionId: this.sessionId,
        id,
        executionId: this._executionId ?? "",
        waitGeneration: 0,
        expectedVersion: this._version ?? 0,
        kind: "follow_up",
        prompt: String(data.question ?? ""),
        options: [],
        multi: false,
        allowCustom: true,
        schema: {},
        questions: [],
        answer: async (value: unknown) => {
          await this.socket.send({
            action: "follow_up_answer",
            session_id: this.sessionId,
            answer: value,
          });
        },
        decline: async () => {
          await this.socket.send({
            action: "follow_up_answer",
            session_id: this.sessionId,
            answer: { _cancelled: true },
          });
        },
        raw: data,
      };
      this.queue.push(questionEvent);
      return;
    }

    if (what === "result") {
      const usage = parseUsage(data);
      if (usage) {
        this._usage = usage;
        this.queue.push({ type: "usage", sessionId: this.sessionId, usage, raw: data });
      }
      const status = this._status && STOPPING_STATUSES.has(this._status) ? "cancelled" : "completed";
      const content = typeof data.content === "string" ? data.content : this.textParts.join("");
      const result = this.buildResult(data, status, content);
      this.queue.push({ type: "done", sessionId: this.sessionId, result, raw: data });
      this.completeTerminal(result);
      return;
    }

    if (what === "local_command") {
      const content = typeof data.content === "string" ? data.content : "";
      const localCommand = typeof data.command === "string" && data.command ? data.command : undefined;
      const result = this.buildResult(data, "completed", content, localCommand);
      this.queue.push({ type: "done", sessionId: this.sessionId, result, raw: data });
      this.completeTerminal(result);
      return;
    }

    if (what === "cancelled") {
      const result = this.buildResult(data, "cancelled", this.textParts.join(""));
      this.queue.push({ type: "done", sessionId: this.sessionId, result, raw: data });
      this.completeTerminal(result);
      return;
    }

    if (what === "error") {
      const code = typeof data.code === "string" ? data.code : undefined;
      if (!this._executionId && code === "request_pending") {
        return;
      }
      if (this._executionId && (code === "request_pending" || code === "request_conflict")) {
        return;
      }
      const message =
        (typeof data.content === "string" && data.content) ||
        (typeof data.message === "string" && data.message) ||
        "The turn failed";
      const reason = typeof data.reason === "string" ? data.reason : null;
      const retryable = typeof data.retryable === "boolean" ? data.retryable : null;
      const errKind = typeof data.kind === "string" ? data.kind : null;
      const issues = Array.isArray(data.issues) ? data.issues : undefined;

      this.queue.push({
        type: "error",
        sessionId: this.sessionId,
        message,
        code,
        reason,
        retryable,
        kind: errKind,
        issues,
        raw: data,
      });

      const err = !this._executionId
        ? new TurnRefusedError(message, { code, payload: data })
        : new TurnFailedError(message, {
            code,
            reason,
            retryable,
            kind: errKind,
            issues,
            payload: data,
          });
      this.failTerminal(err, false);
    }
  }

  private bindAdmission(data: Record<string, unknown>): void {
    const executionId = typeof data.execution_id === "string" ? data.execution_id : undefined;
    const msgId = typeof data.msg_id === "string" ? data.msg_id : undefined;
    if (!executionId) {
      this.failTerminal(
        new OpenProgramError("The Worker chat_ack did not include an execution_id", {
          code: "admission_unknown",
          payload: data,
        }),
        true,
      );
      return;
    }
    this._executionId = executionId;
    this._msgId = msgId;
    this._replyId = typeof data.reply_id === "string" ? data.reply_id : undefined;
    if (typeof data.status_version === "number" && Number.isInteger(data.status_version)) {
      this._version = data.status_version;
    }

    this.queue.push({
      type: "turn_started",
      sessionId: this.sessionId,
      executionId,
      msgId,
      replyId: this._replyId,
      permissionMode: typeof data.permission_mode === "string" ? data.permission_mode : null,
      raw: data,
    });

    const buffered = this.earlyFrames.splice(0, this.earlyFrames.length);
    for (const f of buffered) {
      if (f.type === "execution.updated" || f.type === "execution.command.updated") {
        this.observeExecution(f);
      }
    }
    for (const f of buffered) {
      if (this.settled) {
        return;
      }
      if (f.type === "chat_response") {
        this.handleFrame(f);
      }
    }
    if (this.cancelRequested && !this.stopSent && !this.settled) {
      void this.cancel().catch(() => {});
    }
  }

  private observeExecution(frame: WireFrame): void {
    const data = asRecord(frame.data);
    const execution = asRecord(frame.execution ?? data.execution);
    if (!this._executionId || execution.execution_id !== this._executionId) {
      return;
    }
    if (this.settled || (this._status && TERMINAL_STATUSES.has(this._status))) {
      return;
    }
    const version = execution.status_version;
    if (typeof version === "number" && Number.isInteger(version)) {
      if (this._version !== undefined && version < this._version) {
        return;
      }
      if (version === this._version && this._status) {
        return;
      }
      this._version = version;
    }
    if (typeof execution.event_sequence === "number" && execution.event_sequence > this.lastExecutionSeq) {
      this.lastExecutionSeq = execution.event_sequence;
    }
    const status = typeof execution.status === "string" ? execution.status : "";
    if (!status || status === this._status) {
      return;
    }
    this._status = status;
    const reason = typeof execution.reason_code === "string" ? execution.reason_code : null;
    this.queue.push({
      type: "status",
      sessionId: this.sessionId,
      status,
      reason,
      statusVersion: this._version,
      raw: execution,
    });
    if (TERMINAL_STATUSES.has(status)) {
      this.endReason = reason ?? status;
      this.scheduleEndGrace();
    }
  }

  private scheduleEndGrace(): void {
    if (this.endGraceTimer !== undefined) {
      return;
    }
    this.endGraceTimer = setTimeout(() => {
      if (this.settled) {
        return;
      }
      if (this._status === "cancelled") {
        const result = this.buildResult({}, "cancelled", this.textParts.join(""));
        this.queue.push({ type: "done", sessionId: this.sessionId, result, raw: {} });
        this.completeTerminal(result);
        return;
      }
      if (this._status === "completed") {
        if (this.snapshotContent !== undefined) {
          const raw = this.snapshotRaw ?? {};
          const result = this.buildResult(raw, "completed", this.snapshotContent);
          this.queue.push({ type: "done", sessionId: this.sessionId, result, raw });
          this.completeTerminal(result);
          return;
        }
        const message =
          "The execution completed without a result frame; inspect the stored conversation";
        const payload = {
          session_id: this.sessionId,
          execution_id: this._executionId,
          msg_id: this._msgId,
          client_request_id: this.clientRequestId,
        };
        this.queue.push({
          type: "error",
          sessionId: this.sessionId,
          message,
          code: "result_unavailable",
          raw: payload,
        });
        this.failTerminal(
          new OpenProgramError(message, { code: "result_unavailable", payload }),
          false,
        );
        return;
      }
      const code = this.endReason ?? this._status ?? "failed";
      const message = `The turn ended on the Worker (${code})`;
      this.queue.push({
        type: "error",
        sessionId: this.sessionId,
        message,
        code,
        raw: {},
      });
      this.failTerminal(new TurnFailedError(message, { code }), false);
    }, END_GRACE_MS);
  }

  private handleStreamEvent(data: Record<string, unknown>): void {
    const ev = asRecord(data.event);
    const kind = typeof ev.type === "string" ? ev.type : "";
    if (!kind) {
      return;
    }
    if (kind === "text") {
      const text = typeof ev.text === "string" ? ev.text : "";
      this.textParts.push(text);
      this.queue.push({ type: "text_delta", sessionId: this.sessionId, text, raw: data });
      return;
    }
    if (kind === "thinking") {
      const text = typeof ev.text === "string" ? ev.text : "";
      this.queue.push({ type: "thinking_delta", sessionId: this.sessionId, text, raw: data });
      return;
    }
    if (kind === "tool_preparing") {
      this.queue.push(toToolPreparingEvent(this.sessionId, ev, data));
      return;
    }
    if (kind === "tool_use") {
      const id = String(ev.tool_call_id ?? "");
      const name = String(ev.tool ?? "");
      const args = parseArguments(ev.input);
      if (id && this.toolCalls.has(id)) {
        return; // Deduplicate repeated tool_use emitted when resuming from an approval wait.
      }
      if (id) {
        this.toolCalls.set(id, { id, name, arguments: args });
      }
      this.queue.push({
        type: "tool_use",
        sessionId: this.sessionId,
        id,
        name,
        arguments: args,
        raw: data,
      });
      return;
    }
    if (kind === "tool_result") {
      this.queue.push({
        type: "tool_result",
        sessionId: this.sessionId,
        id: String(ev.tool_call_id ?? ""),
        name: String(ev.tool ?? ""),
        output: ev.result,
        isError: Boolean(ev.is_error),
        raw: data,
      });
      return;
    }
    this.queue.push({ type: "other", sessionId: this.sessionId, kind, raw: data });
  }

  private handleQuestionAsked(data: Record<string, unknown>): void {
    if (!this._executionId || data.execution_id !== this._executionId) {
      return;
    }
    const id = String(data.id ?? "");
    const generation = typeof data.wait_generation === "number" ? data.wait_generation : 0;
    const expectedVersion =
      typeof data.expected_version === "number" ? data.expected_version : (this._version ?? 0);
    const dedupeKey = `${id}:${generation}:${expectedVersion}`;
    if (id && this.seenWaits.has(dedupeKey)) {
      return;
    }
    if (id) {
      this.seenWaits.add(dedupeKey);
    }

    const answerWait = async (how: "answer" | "decline", value?: unknown): Promise<void> => {
      if (how === "answer") {
        await this.sendExecutionCommand(
          "execution.wait.answer",
          { wait_id: id, generation, answer: value },
          expectedVersion,
        );
      } else {
        const payload: Record<string, unknown> = { wait_id: id, generation };
        if (typeof value === "string" && value) {
          payload.reason = value;
        }
        await this.sendExecutionCommand("execution.wait.decline", payload, expectedVersion);
      }
    };

    if (data.kind === "approval") {
      const scopes =
        Array.isArray(data.allowed_scopes) && data.allowed_scopes.length > 0
          ? data.allowed_scopes.map(String)
          : ["once"];
      const req: ApprovalRequestEvent = {
        type: "approval_request",
        sessionId: this.sessionId,
        id,
        executionId: this._executionId,
        waitGeneration: generation,
        expectedVersion,
        tool: typeof data.tool === "string" ? data.tool : null,
        arguments: data.args,
        prompt: String(data.prompt ?? ""),
        reason: String(data.reason ?? ""),
        detail: String(data.detail ?? ""),
        riskLevel: typeof data.risk_level === "string" ? data.risk_level : null,
        scopes,
        approve: (scope: ApprovalScope = "once") =>
          answerWait("answer", { answer: "approve", scope }),
        deny: (reason?: string) => answerWait("decline", reason),
        raw: data,
      };
      this.queue.push(req);
      return;
    }

    const question: QuestionEvent = {
      type: "question",
      sessionId: this.sessionId,
      id,
      executionId: this._executionId,
      waitGeneration: generation,
      expectedVersion,
      kind: String(data.kind ?? "ask"),
      prompt: String(data.prompt ?? ""),
      options: Array.isArray(data.options) ? data.options.map(String) : [],
      multi: Boolean(data.multi),
      allowCustom: data.allow_custom !== false,
      schema: asRecord(data.schema),
      questions: Array.isArray(data.questions) ? data.questions : [],
      answer: (value: unknown) => answerWait("answer", value),
      decline: (reason?: string) => answerWait("decline", reason),
      raw: data,
    };
    this.queue.push(question);
  }

  private async sendExecutionCommand(
    action: string,
    payload: Record<string, unknown>,
    expectedVersion?: number,
    byRequest?: string,
  ): Promise<Record<string, unknown>> {
    const commandId = `sdk-${randomHex(24)}`;
    const request: Record<string, unknown> = byRequest
      ? {
          type: "execution.command",
          action,
          command_id: commandId,
          session_id: this.sessionId,
          client_request_id: byRequest,
          payload,
        }
      : {
          type: "execution.command",
          action,
          command_id: commandId,
          execution_id: this._executionId,
          expected_version: expectedVersion ?? this._version ?? 0,
          payload,
        };

    const frame = await this.socket.ask(
      request,
      (f) => {
        if (f.type !== "execution.command.updated") {
          return false;
        }
        const cmd = asRecord(f.command ?? asRecord(f.data).command);
        return cmd.command_id === commandId;
      },
      { timeoutMs: COMMAND_TIMEOUT_MS },
    );

    const commandState = asRecord(frame.command ?? asRecord(frame.data).command);
    const status = typeof commandState.status === "string" ? commandState.status : "";
    if (status === "rejected") {
      const code =
        typeof commandState.rejection_code === "string" ? commandState.rejection_code : "rejected";
      throw new CommandRejectedError(`The Worker refused ${action} (${code})`, {
        code,
        payload: commandState,
      });
    }
    if (!CONFIRMED_COMMAND_STATUSES.has(status)) {
      throw new OpenProgramError(`The Worker did not confirm ${action} (status: ${status || "unknown"})`, {
        code: "command_unconfirmed",
        payload: commandState,
      });
    }
    return commandState;
  }

  private async sendStop(): Promise<void> {
    if (this.settled) {
      return;
    }
    if (this._executionId) {
      await this.sendExecutionCommand("execution.cancel", {});
      return;
    }
    if (this.socket.capabilities.has("cancel_by_request")) {
      await this.sendExecutionCommand("execution.cancel", {}, undefined, this.clientRequestId);
    }
  }

  private buildResult(
    data: Record<string, unknown>,
    status: string,
    text: string,
    localCommand?: string,
  ): TurnResult {
    return {
      sessionId: this.sessionId,
      text,
      status,
      executionId: this._executionId,
      msgId: this._msgId,
      replyId:
        (typeof data.assistant_msg_id === "string" && data.assistant_msg_id) ||
        this._replyId ||
        (this._msgId ? `${this._msgId}_reply` : undefined),
      structuredOutput: data.structured_output,
      toolCalls: [...this.toolCalls.values()],
      usage: this._usage,
      localCommand,
      raw: data,
    };
  }

  private cleanup(): void {
    if (this.endGraceTimer !== undefined) {
      clearTimeout(this.endGraceTimer);
      this.endGraceTimer = undefined;
    }
    if (this.turnTimer !== undefined) {
      clearTimeout(this.turnTimer);
      this.turnTimer = undefined;
    }
    if (this.removeSignalListener) {
      this.removeSignalListener();
      this.removeSignalListener = null;
    }
    if (this.unsubReconnect) {
      this.unsubReconnect();
      this.unsubReconnect = null;
    }
    if (this.subscription) {
      this.subscription.unsubscribe();
      this.subscription = null;
    }
    this.internalAbort.abort();
  }

  private completeTerminal(result: TurnResult): void {
    if (this.settled) {
      return;
    }
    this.settled = true;
    this._status = result.status;
    this.cleanup();
    this.queue.finish();
    this.resolveDone(result);
  }

  private failTerminal(error: Error, failQueue: boolean): void {
    if (this.settled) {
      return;
    }
    this.settled = true;
    if (error instanceof TurnFailedError && (!this._status || !TERMINAL_STATUSES.has(this._status))) {
      this._status = "failed";
    }
    this.cleanup();
    if (failQueue) {
      this.queue.fail(error);
    } else {
      this.queue.finish();
    }
    this.rejectDone(error);
  }
}

export interface TurnsResourceConfig {
  clientName: string;
  clientVersion: string;
}

export class TurnsResource {
  private readonly socket: WorkerSocket;
  private readonly http: HttpTransport;
  private readonly identity: TurnsResourceConfig;

  constructor(socket: WorkerSocket, http: HttpTransport, identity: TurnsResourceConfig) {
    this.socket = socket;
    this.http = http;
    this.identity = identity;
  }

  /**
   * Send a prompt to the Worker and stream typed {@link TurnEvent} items over WebSocket.
   */
  stream(prompt: string, options: TurnStreamOptions = {}): TurnStream {
    if (
      options.clientRequestId !== undefined &&
      options.idempotencyKey !== undefined &&
      options.clientRequestId !== options.idempotencyKey
    ) {
      throw new OpenProgramError(
        "clientRequestId and idempotencyKey must identify the same request",
        { code: "invalid_argument" },
      );
    }
    const clientRequestId = options.clientRequestId ?? options.idempotencyKey ?? randomHex(32);
    if (clientRequestId.length === 0 || clientRequestId.length > 128) {
      throw new OpenProgramError("clientRequestId must contain 1 to 128 characters", {
        code: "invalid_argument",
      });
    }

    const sessionId = options.sessionId ?? newSessionId();
    const command: Record<string, unknown> = {
      action: "chat",
      text: prompt,
      session_id: sessionId,
      client_request_id: clientRequestId,
      client: {
        name: this.identity.clientName,
        version: this.identity.clientVersion,
      },
    };
    if (options.agentId) command.agent_id = options.agentId;
    if (options.projectId) command.project_id = options.projectId;
    if (options.model) command.turn_model = options.model;
    if (options.effort) command.turn_effort = options.effort;
    if (options.permissionMode) command.turn_permission_mode = options.permissionMode;
    if (options.interactive === false) command.interaction = "non-interactive";
    if (options.responseFormat !== undefined) command.response_format = options.responseFormat;
    if (options.branchId) command.branch_id = options.branchId;
    if (options.noWeb) command.turn_no_web = true;
    if (options.attachments && options.attachments.length > 0) {
      command.attachments = options.attachments;
    }
    if (options.maxIterations !== undefined) {
      command.max_iterations = Math.trunc(options.maxIterations);
    }

    return new LiveTurnStream(this.socket, this.http, sessionId, clientRequestId, command, {
      signal: options.signal,
      timeoutMs: options.timeoutMs,
    });
  }

  /**
   * Send a prompt, optionally handle streaming text / approval / question callbacks,
   * and await the final {@link TurnResult}.
   */
  async run(prompt: string, options: TurnRunOptions = {}): Promise<TurnResult> {
    const { onText, onEvent, onApproval, onQuestion, ...streamOptions } = options;
    if (streamOptions.interactive === undefined && !onApproval && !onQuestion) {
      streamOptions.interactive = false;
    }

    const turn = this.stream(prompt, streamOptions);
    for await (const event of turn) {
      if (onEvent) {
        await onEvent(event);
      }
      if (event.type === "text_delta" && onText) {
        await onText(event.text);
      } else if (event.type === "approval_request") {
        if (!onApproval) {
          await event.deny();
        } else {
          const verdict = await onApproval(event);
          if (typeof verdict === "boolean") {
            if (verdict) {
              await event.approve("once");
            } else {
              await event.deny();
            }
          } else if (typeof verdict === "string") {
            await event.approve(verdict);
          } else if (verdict && verdict.approve) {
            await event.approve(verdict.scope ?? "once");
          } else {
            await event.deny(verdict?.reason);
          }
        }
      } else if (event.type === "question") {
        const canAsk = Boolean(onQuestion) && event.kind !== PROTECTED_FORM_KIND;
        const answer = canAsk && onQuestion ? await onQuestion(event) : undefined;
        if (answer === undefined || answer === null) {
          await event.decline();
        } else {
          await event.answer(answer);
        }
      }
    }

    return turn.result();
  }
}
