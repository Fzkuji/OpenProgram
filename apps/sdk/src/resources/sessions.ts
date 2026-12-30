/**
 * Sessions resource — CRUD, messages, transcript reading, branching/forking, and rewind.
 */

import { NotFoundError, OpenProgramError } from "../errors.js";
import type { HttpTransport } from "../http.js";
import { encodePathSegment } from "../http.js";
import type {
  RequestOptions,
  SessionArchiveResult,
  SessionCreateOptions,
  SessionDeleteResult,
  SessionForkOptions,
  SessionForkResult,
  SessionInfo,
  SessionListOptions,
  SessionMessage,
  SessionMessagesOptions,
  SessionRewindMode,
  SessionRewindOptions,
  SessionRewindPlan,
  SessionRewindPlanOptions,
  SessionRewindPoint,
  SessionRewindResult,
  SessionRewindSwitchOptions,
  SessionTranscriptOptions,
  SessionTranscriptResult,
} from "../types.js";
import type { WorkerSocket } from "../ws.js";

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

export function extractMessageText(content: unknown): string {
  if (typeof content === "string") {
    return content;
  }
  if (Array.isArray(content)) {
    let out = "";
    for (const part of content) {
      if (part && typeof part === "object") {
        const rec = part as Record<string, unknown>;
        if (rec.type === undefined || rec.type === null || rec.type === "text") {
          if (typeof rec.text === "string") {
            out += rec.text;
          }
        }
      }
    }
    return out;
  }
  if (content === null || content === undefined) {
    return "";
  }
  return String(content);
}

function normalizeSession(raw: Record<string, unknown>): SessionInfo {
  return {
    id: String(raw.id ?? ""),
    title: String(raw.title ?? ""),
    agentId: typeof raw.agent_id === "string" ? raw.agent_id : null,
    status: String(raw.status ?? ""),
    busy: typeof raw.busy === "boolean" ? raw.busy : undefined,
    harness: typeof raw.harness === "string" ? raw.harness : undefined,
    model: typeof raw.model === "string" ? raw.model : undefined,
    harnessModel: typeof raw.harness_model === "string" ? raw.harness_model : undefined,
    queued: typeof raw.queued === "number" ? raw.queued : undefined,
    workdir:
      typeof raw.workdir === "string"
        ? raw.workdir
        : typeof raw.work_dir === "string"
          ? raw.work_dir
          : undefined,
    project:
      typeof raw.project === "string"
        ? raw.project
        : typeof raw.project_id === "string"
          ? raw.project_id
          : null,
    archived: Boolean(raw.archived),
    createdAt: typeof raw.created_at === "number" ? raw.created_at : 0,
    updatedAt: typeof raw.updated_at === "number" ? raw.updated_at : 0,
    headId: typeof raw.head_id === "string" ? raw.head_id : null,
    activeBranchId: typeof raw.active_branch_id === "string" ? raw.active_branch_id : null,
    raw,
  };
}

function randomId(prefix: string): string {
  if (typeof globalThis.crypto?.randomUUID === "function") {
    return `${prefix}_${globalThis.crypto.randomUUID().replace(/-/g, "")}`;
  }
  return `${prefix}_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 12)}`;
}

export class SessionsResource {
  private readonly http: HttpTransport;
  private readonly socket: WorkerSocket;

  constructor(http: HttpTransport, socket: WorkerSocket) {
    this.http = http;
    this.socket = socket;
  }

  /** List conversations via `GET /api/sessions/cross/list`. */
  async list(options: SessionListOptions = {}): Promise<SessionInfo[]> {
    const res = await this.http.request<Record<string, unknown>>({
      method: "GET",
      path: "/api/sessions/cross/list",
      query: {
        scope: options.scope ?? "active",
        harness: options.harness,
        status: options.status,
        query: options.query,
        limit: options.limit,
      },
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    const rows = Array.isArray(res?.sessions) ? res.sessions : [];
    return rows
      .filter((row): row is Record<string, unknown> => Boolean(row && typeof row === "object"))
      .map(normalizeSession);
  }

  /** Fetch a single conversation's metadata by exact session ID. Throws {@link NotFoundError} if absent. */
  async get(sessionId: string, options: RequestOptions = {}): Promise<SessionInfo> {
    const rows = await this.list({
      scope: "all",
      query: sessionId,
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    const match = rows.find((row) => row.id === sessionId);
    if (!match) {
      throw new NotFoundError(`Session '${sessionId}' not found`, {
        code: "session_not_found",
        payload: { session_id: sessionId },
      });
    }
    return match;
  }

  /** Create a configured conversation via `POST /api/sessions/cross/new`. */
  async create(options: SessionCreateOptions = {}): Promise<SessionInfo> {
    const body: Record<string, unknown> = {
      title: options.title ?? "",
      agent: options.agent ?? "main",
      source: options.source ?? "sdk-ts",
    };
    if (options.projectId !== undefined) body.project_id = options.projectId;
    if (options.cwd !== undefined) body.cwd = options.cwd;
    if (options.harness !== undefined) body.harness = options.harness;
    if (options.model !== undefined) body.model = options.model;
    if (options.permissionMode !== undefined) body.permission_mode = options.permissionMode;

    const res = await this.http.request<Record<string, unknown>>({
      method: "POST",
      path: "/api/sessions/cross/new",
      body,
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    return normalizeSession(asRecord(res));
  }

  /** Permanently delete a conversation via `POST /api/sessions/delete`. */
  async delete(sessionId: string, options: RequestOptions = {}): Promise<SessionDeleteResult> {
    const res = await this.http.request<Record<string, unknown>>({
      method: "POST",
      path: "/api/sessions/delete",
      body: { session_id: sessionId },
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    const rec = asRecord(res);
    return {
      deleted: rec.deleted !== false,
      sessionId: typeof rec.session_id === "string" ? rec.session_id : sessionId,
      raw: rec,
    };
  }

  /** Archive a conversation (reversible) via `POST /api/sessions/archive`. */
  async archive(sessionId: string, options: RequestOptions = {}): Promise<SessionArchiveResult> {
    const res = await this.http.request<Record<string, unknown>>({
      method: "POST",
      path: "/api/sessions/archive",
      body: { session_id: sessionId },
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    const rec = asRecord(res);
    return {
      sessionId: typeof rec.session_id === "string" ? rec.session_id : sessionId,
      archived: rec.archived !== false,
      raw: rec,
    };
  }

  /** Unarchive a conversation via `POST /api/sessions/unarchive`. */
  async unarchive(sessionId: string, options: RequestOptions = {}): Promise<SessionArchiveResult> {
    const res = await this.http.request<Record<string, unknown>>({
      method: "POST",
      path: "/api/sessions/unarchive",
      body: { session_id: sessionId },
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    const rec = asRecord(res);
    return {
      sessionId: typeof rec.session_id === "string" ? rec.session_id : sessionId,
      archived: Boolean(rec.archived),
      raw: rec,
    };
  }

  /**
   * Read the stored messages of a conversation's active branch via the Worker
   * WebSocket `load_session` action (matching `openprogram.interfaces.sdk.AsyncSession.messages`).
   */
  async messages(sessionId: string, options: SessionMessagesOptions = {}): Promise<SessionMessage[]> {
    let frame: Record<string, unknown>;
    try {
      frame = await this.socket.ask(
        { action: "load_session", session_id: sessionId },
        (f) => f.type === "session_loaded" && asRecord(f.data).id === sessionId,
        { timeoutMs: options.timeoutMs, signal: options.signal },
      );
    } catch (err) {
      if (err instanceof OpenProgramError && err.code === "session_not_found") {
        throw new NotFoundError(`Session '${sessionId}' not found`, {
          code: "session_not_found",
          payload: err.payload,
          cause: err,
        });
      }
      throw err;
    }

    const data = asRecord(frame.data);
    const rows: Record<string, unknown>[] = [];
    if (Array.isArray(data.messages)) {
      for (const item of data.messages) {
        if (item && typeof item === "object") {
          rows.push(item as Record<string, unknown>);
        }
      }
    } else if (Array.isArray(data.turns)) {
      for (const turn of data.turns) {
        const turnRec = asRecord(turn);
        if (Array.isArray(turnRec.rows)) {
          for (const row of turnRec.rows) {
            if (row && typeof row === "object") {
              rows.push(row as Record<string, unknown>);
            }
          }
        }
      }
    }

    const includeAll = Boolean(options.includeAllRoles);
    const out: SessionMessage[] = [];
    for (const row of rows) {
      const role = typeof row.role === "string" ? row.role : "";
      if (!includeAll && role !== "user" && role !== "assistant") {
        continue;
      }
      out.push({
        id: String(row.id ?? ""),
        role,
        text: extractMessageText(row.content),
        raw: row,
      });
    }
    return out;
  }

  /** Read a formatted conversation transcript over HTTP via `GET /api/sessions/cross/read`. */
  async readTranscript(
    sessionId: string,
    options: SessionTranscriptOptions = {},
  ): Promise<SessionTranscriptResult> {
    const res = await this.http.request<Record<string, unknown>>({
      method: "GET",
      path: "/api/sessions/cross/read",
      query: {
        target: sessionId,
        head_id: options.headId,
        start_turn: options.startTurn,
        end_turn: options.endTurn,
        last: options.last,
        no_tools: options.noTools,
        max_chars: options.maxChars,
      },
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    const rec = asRecord(res);
    return {
      ok: Boolean(rec.ok),
      kind: String(rec.kind ?? "transcript"),
      sessionId: typeof rec.session_id === "string" ? rec.session_id : sessionId,
      headId: typeof rec.head_id === "string" ? rec.head_id : null,
      status: typeof rec.status === "string" ? rec.status : undefined,
      transcript: typeof rec.transcript === "string" ? rec.transcript : undefined,
      output: typeof rec.output === "string" ? rec.output : undefined,
      raw: rec,
    };
  }

  /**
   * Fork a conversation:
   * - Default (in-place): moves HEAD to `options.msgId` via `POST /api/chat/branch` so the next turn forks a sibling branch.
   * - When `options.newSession === true`: copies the conversation up to `options.msgId` (or HEAD) into a new session via `POST /api/chat/branch_session`.
   */
  async fork(sessionId: string, options: SessionForkOptions = {}): Promise<SessionForkResult> {
    if (options.newSession) {
      const body: Record<string, unknown> = { session_id: sessionId };
      if (options.msgId !== undefined) body.msg_id = options.msgId;
      if (options.title !== undefined) body.title = options.title;
      if (options.branchId !== undefined) body.branch_id = options.branchId;

      const res = await this.http.request<Record<string, unknown>>({
        method: "POST",
        path: "/api/chat/branch_session",
        body,
        timeoutMs: options.timeoutMs,
        signal: options.signal,
        headers: options.headers,
      });
      const rec = asRecord(res);
      return {
        sessionId: typeof rec.session_id === "string" ? rec.session_id : sessionId,
        newSessionId: typeof rec.new_session_id === "string" ? rec.new_session_id : undefined,
        ok: typeof rec.ok === "boolean" ? rec.ok : true,
        raw: rec,
      };
    }

    if (!options.msgId) {
      throw new OpenProgramError("sessions.fork() requires `msgId` unless `newSession: true` is set", {
        code: "invalid_argument",
      });
    }
    const body: Record<string, unknown> = {
      session_id: sessionId,
      msg_id: options.msgId,
    };
    if (options.branchId !== undefined) {
      body.branch_id = options.branchId;
    }
    const res = await this.http.request<Record<string, unknown>>({
      method: "POST",
      path: "/api/chat/branch",
      body,
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    const rec = asRecord(res);
    return {
      sessionId: typeof rec.session_id === "string" ? rec.session_id : sessionId,
      headId: typeof rec.head_id === "string" ? rec.head_id : options.msgId,
      previousHeadId: typeof rec.previous_head_id === "string" ? rec.previous_head_id : null,
      activeBranchId: typeof rec.active_branch_id === "string" ? rec.active_branch_id : null,
      raw: rec,
    };
  }

  /** List rewindable messages for a conversation via `POST /api/chat/rewind_points`. */
  async rewindPoints(sessionId: string, options: RequestOptions = {}): Promise<SessionRewindPoint[]> {
    const res = await this.http.request<Record<string, unknown>>({
      method: "POST",
      path: "/api/chat/rewind_points",
      body: { session_id: sessionId },
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    const points = Array.isArray(res?.points) ? res.points : [];
    return points
      .filter((p): p is Record<string, unknown> => Boolean(p && typeof p === "object"))
      .map((p) => ({
        msgId: String(p.msg_id ?? p.id ?? ""),
        text: typeof p.text === "string" ? p.text : undefined,
        raw: p,
      }));
  }

  /** Compute a rewind plan and `planHash` via `POST /api/chat/rewind_plan`. */
  async rewindPlan(sessionId: string, options: SessionRewindPlanOptions): Promise<SessionRewindPlan> {
    const mode: SessionRewindMode = options.mode ?? "code_and_conversation";
    const body: Record<string, unknown> = {
      session_id: sessionId,
      msg_id: options.msgId,
      mode,
    };
    if (options.restoreObserved !== undefined) {
      body.restore_observed = options.restoreObserved;
    }
    const res = await this.http.request<Record<string, unknown>>({
      method: "POST",
      path: "/api/chat/rewind_plan",
      body,
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    const rec = asRecord(res);
    return {
      planHash: String(rec.plan_hash ?? ""),
      mode: (typeof rec.mode === "string" ? rec.mode : mode) as SessionRewindMode,
      raw: rec,
    };
  }

  /**
   * Rewind a conversation to `options.msgId` via `POST /api/chat/rewind`.
   * If `options.planHash` is omitted, fetches `POST /api/chat/rewind_plan` first.
   */
  async rewind(sessionId: string, options: SessionRewindOptions): Promise<SessionRewindResult> {
    const mode: SessionRewindMode = options.mode ?? "code_and_conversation";
    let planHash = options.planHash;
    if (!planHash) {
      const plan = await this.rewindPlan(sessionId, {
        msgId: options.msgId,
        mode,
        restoreObserved: options.restoreObserved,
        timeoutMs: options.timeoutMs,
        signal: options.signal,
        headers: options.headers,
      });
      planHash = plan.planHash;
      if (!planHash) {
        throw new OpenProgramError("Worker rewind_plan response did not include a plan_hash", {
          code: "invalid_rewind_plan",
          payload: plan.raw,
        });
      }
    }

    const body: Record<string, unknown> = {
      session_id: sessionId,
      msg_id: options.msgId,
      plan_hash: planHash,
      idempotency_key: options.idempotencyKey ?? randomId("rewind"),
      mode,
    };
    if (options.restoreObserved !== undefined) {
      body.restore_observed = options.restoreObserved;
    }
    const res = await this.http.request<Record<string, unknown>>({
      method: "POST",
      path: "/api/chat/rewind",
      body,
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    const rec = asRecord(res);
    return {
      status: String(rec.status ?? ""),
      mode: String(rec.mode ?? mode),
      newHeadId: typeof rec.new_head_id === "string" ? rec.new_head_id : null,
      headChanged: Boolean(rec.head_changed),
      turnsReverted: typeof rec.turns_reverted === "number" ? rec.turns_reverted : 0,
      userText: typeof rec.user_text === "string" ? rec.user_text : "",
      restoredPaths: Array.isArray(rec.restored_paths)
        ? rec.restored_paths.filter((p): p is string => typeof p === "string")
        : [],
      skipped: Array.isArray(rec.skipped) ? rec.skipped : [],
      observed: Array.isArray(rec.observed) ? rec.observed : [],
      marks: Array.isArray(rec.marks) ? rec.marks : [],
      errors: Array.isArray(rec.errors) ? rec.errors.map(String) : [],
      raw: rec,
    };
  }

  /** Undo the most recent conversation rewind via `POST /api/chat/rewind_undo`. */
  async rewindUndo(
    sessionId: string,
    options: SessionRewindSwitchOptions = {},
  ): Promise<Record<string, unknown>> {
    const body: Record<string, unknown> = { session_id: sessionId };
    if (options.edgeId !== undefined) body.edge_id = options.edgeId;
    if (options.expectedHeadId !== undefined) body.expected_head_id = options.expectedHeadId;
    const res = await this.http.request<Record<string, unknown>>({
      method: "POST",
      path: "/api/chat/rewind_undo",
      body,
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    return asRecord(res);
  }

  /** Redo an undone conversation rewind via `POST /api/chat/rewind_redo`. */
  async rewindRedo(
    sessionId: string,
    options: SessionRewindSwitchOptions = {},
  ): Promise<Record<string, unknown>> {
    const body: Record<string, unknown> = { session_id: sessionId };
    if (options.edgeId !== undefined) body.edge_id = options.edgeId;
    if (options.expectedHeadId !== undefined) body.expected_head_id = options.expectedHeadId;
    const res = await this.http.request<Record<string, unknown>>({
      method: "POST",
      path: "/api/chat/rewind_redo",
      body,
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    return asRecord(res);
  }

  /** Export a conversation transcript as Markdown or HTML via `GET /api/sessions/{sessionId}/export`. */
  async export(
    sessionId: string,
    options: RequestOptions & { format?: "md" | "html"; language?: "en" | "zh"; opened?: boolean } = {},
  ): Promise<string> {
    const format = options.format ?? "md";
    const res = await this.http.request<unknown>({
      method: "GET",
      path: `/api/sessions/${encodePathSegment(sessionId)}/export`,
      query: {
        format,
        language: options.language ?? "en",
        opened: options.opened ? true : undefined,
      },
      accept: format === "html" ? "text/html" : "text/markdown",
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    return typeof res === "string" ? res : JSON.stringify(res);
  }

  /** Export a conversation transcript as binary PDF bytes via `GET /api/sessions/{sessionId}/export?format=pdf`. */
  async exportPdf(
    sessionId: string,
    options: RequestOptions & { language?: "en" | "zh"; opened?: boolean } = {},
  ): Promise<Uint8Array> {
    return this.http.requestBytes({
      method: "GET",
      path: `/api/sessions/${encodePathSegment(sessionId)}/export`,
      query: {
        format: "pdf",
        language: options.language ?? "en",
        opened: options.opened ? true : undefined,
      },
      accept: "application/pdf",
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
  }
}
