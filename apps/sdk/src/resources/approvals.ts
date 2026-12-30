/**
 * Approvals resource — inspect pending approval waits and submit decisions.
 */

import type { HttpTransport } from "../http.js";
import { encodePathSegment } from "../http.js";
import type {
  ApprovalDecisionInput,
  ApprovalDecisionResult,
  ApprovalDecisionVerb,
  ApprovalRespondOptions,
  ApprovalScope,
  ListApprovalsOptions,
  PendingApproval,
  RequestOptions,
} from "../types.js";

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

function normalizeApproval(raw: Record<string, unknown>): PendingApproval {
  return {
    waitId: String(raw.wait_id ?? ""),
    executionId: String(raw.execution_id ?? ""),
    kind: String(raw.kind ?? "approval"),
    status: String(raw.status ?? "open"),
    claimGeneration: typeof raw.claim_generation === "number" ? raw.claim_generation : 0,
    expiresAt: typeof raw.expires_at === "number" ? raw.expires_at : 0,
    createdAt: typeof raw.created_at === "number" ? raw.created_at : 0,
    request: asRecord(raw.request),
    escalation:
      raw.escalation && typeof raw.escalation === "object"
        ? (raw.escalation as Record<string, unknown>)
        : null,
    remoteWorkerId: typeof raw.remote_worker_id === "string" ? raw.remote_worker_id : undefined,
    raw,
  };
}

export class ApprovalsResource {
  private readonly http: HttpTransport;

  constructor(http: HttpTransport) {
    this.http = http;
  }

  /** List pending approval waits via `GET /api/approvals/pending`. */
  async list(options: ListApprovalsOptions = {}): Promise<PendingApproval[]> {
    const res = await this.http.request<Record<string, unknown>>({
      method: "GET",
      path: "/api/approvals/pending",
      query: {
        session_id: options.sessionId,
        execution_id: options.executionId,
        include_all: options.includeAll ? true : undefined,
      },
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    const rows = Array.isArray(res?.approvals) ? res.approvals : [];
    return rows
      .filter((row): row is Record<string, unknown> => Boolean(row && typeof row === "object"))
      .map(normalizeApproval);
  }

  /**
   * Approve or deny a pending wait via `POST /api/approvals/{waitId}/decide`.
   * Accepts either a verb (`"approve" | "deny"`) plus optional options, or an
   * `{ decision, scope?, reason? }` object.
   */
  async respond(
    waitId: string,
    decision: ApprovalDecisionVerb | ApprovalDecisionInput,
    options: ApprovalRespondOptions = {},
  ): Promise<ApprovalDecisionResult> {
    const decisionVerb = typeof decision === "string" ? decision : decision.decision;
    const scope: ApprovalScope =
      (typeof decision === "object" ? decision.scope : undefined) ?? options.scope ?? "once";
    const reason =
      (typeof decision === "object" ? decision.reason : undefined) ?? options.reason ?? "";

    const res = await this.http.request<Record<string, unknown>>({
      method: "POST",
      path: `/api/approvals/${encodePathSegment(waitId)}/decide`,
      body: {
        decision: decisionVerb,
        scope,
        reason,
      },
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    return asRecord(res);
  }

  /** Convenience helper to approve a pending wait. */
  async approve(
    waitId: string,
    options: ApprovalRespondOptions = {},
  ): Promise<ApprovalDecisionResult> {
    return this.respond(waitId, "approve", options);
  }

  /** Convenience helper to deny a pending wait. */
  async deny(
    waitId: string,
    reason = "",
    options: RequestOptions = {},
  ): Promise<ApprovalDecisionResult> {
    return this.respond(waitId, "deny", { ...options, reason });
  }

  /** Issue single-use signed HMAC callback URLs via `POST /api/approvals/{waitId}/tokens`. */
  async issueTokens(
    waitId: string,
    options: RequestOptions & { scope?: ApprovalScope; ttlSeconds?: number } = {},
  ): Promise<Record<string, unknown>> {
    const res = await this.http.request<Record<string, unknown>>({
      method: "POST",
      path: `/api/approvals/${encodePathSegment(waitId)}/tokens`,
      body: {
        scope: options.scope ?? "once",
        ttl_seconds: options.ttlSeconds ?? 600,
      },
      timeoutMs: options.timeoutMs,
      signal: options.signal,
      headers: options.headers,
    });
    return asRecord(res);
  }
}
