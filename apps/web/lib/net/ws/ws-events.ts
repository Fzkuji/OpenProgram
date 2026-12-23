/**
 * Typed payloads for the `op:*` window CustomEvents that `use-ws.ts`
 * dispatches when a backend WS frame arrives.
 *
 * One declaration serves both sides: the `WindowEventMap` augmentation at
 * the bottom makes `window.dispatchEvent` reject a mistyped detail AND
 * makes `window.addEventListener("op:job-status", h)` infer `h`'s
 * argument, so neither the dispatcher nor the listeners need
 * `as CustomEvent<...>` / `as EventListener` casts.
 *
 * Each interface mirrors the `data` dict its Python broadcaster builds —
 * the source of truth is cited above each one. Fields stay optional
 * because the payload arrives as untrusted JSON off the socket.
 */

import type { EventCursor, ExecutionSnapshot } from "@/lib/execution/execution-debugger";

/** `openprogram/interfaces/server/websocket_actions/session/permission_rules.py:_broadcast_permission_rules` */
export interface PermissionRulesDetail {
  scope?: "global" | "project";
  project_id?: string;
  allow?: string[];
  deny?: string[];
  ask?: string[];
  global_rules?: {
    allow?: string[];
    deny?: string[];
    ask?: string[];
  };
}

/** `openprogram/runtime/jobs/runner.py:_broadcast_job_status` */
export interface JobResource {
  admission_id?: string | null;
  resource_state: string;
  queue_wait?: {
    state: string;
    reason_code?: string | null;
    since?: number | null;
    position?: number | null;
  } | null;
  resource_lease_generation?: number | null;
  owner_instance_id?: string | null;
  limits: Record<string, unknown>;
  usage: {
    scope?: string;
    tokens?: { actual: number | null; reserved: number | null; limit: number | null };
    cost_usd?: {
      actual: string | null;
      reserved: string | null;
      limit: string | null;
      known: boolean | null;
      unknown_events: number | null;
    };
    runtime_seconds?: { used: number | null; limit: number | null };
    idle_seconds?: { used: number | null; limit: number | null };
    shared_remaining?: {
      tokens: number | null;
      cost_usd: string | null;
      cost_unknown_events: number | null;
    };
    /** This Job and every helper it started. */
    subtree?: { tokens: number | null; cost_usd: string | null };
  };
  reservation?: Record<string, unknown> | null;
}

export interface JobResourceView {
  job_id: string;
  execution_id?: string;
  project_id?: string;
  session_id?: string;
  parent_execution_id?: string | null;
  label?: string | null;
  subject?: string | null;
  /** The Job's prompt, shortened. */
  prompt_summary?: string | null;
  status_version?: number;
  capabilities?: {
    pause: boolean;
    step: boolean;
    steer: boolean;
    fork: boolean;
    retry: boolean;
    safe_point_kinds: string[];
    state_schema_version: number | null;
  };
  checkpoint_head_id?: string | null;
  event_cursor?: {
    execution_id: string;
    next_sequence: number;
    snapshot_status_version: number;
  };
  execution?: Record<string, unknown>;
  resource?: JobResource | null;
  status: string;
}

export interface JobStatusDetail {
  job_id?: string;
  session_id?: string;
  status?: string;
  parent_msg_id?: string | null;
  /** The Job this Job's agent continues, as the server names it. */
  continues_job_id?: string | null;
  target_branch_head_id?: string | null;
  head_id?: string | null;
  label?: string | null;
  subject?: string | null;
  error?: string | null;
  created_at?: number | string | null;
  started_at?: number | string | null;
  completed_at?: number | string | null;
  resource?: JobResourceView | null;
  /** The conversations that show the Job's run. */
  conversations?: string[];
}

/** `openprogram/runtime/execution/event_effects.py:_payload` */
export interface ExecutionUpdateDetail {
  execution?: ExecutionSnapshot;
  event_cursor?: EventCursor;
  event_sequence?: number;
  /** The conversations that show the run: its own and those above it. */
  conversations?: string[];
  /** The run's tool calls that have not returned, by id. */
  open_calls?: string[];
}

/**
 * Reply-envelope shape shared by `op:job-message` and the
 * `op:ws-message` catch-all: the original frame's `type` plus its
 * `data` dict, re-emitted so the panel that issued the request can
 * correlate the response.
 */
export interface WsEnvelopeDetail<T = Record<string, unknown>> {
  type?: string;
  data?: T;
}

declare global {
  interface WindowEventMap {
    "op:permission-rules": CustomEvent<PermissionRulesDetail>;
    "op:job-status": CustomEvent<JobStatusDetail>;
    "op:job-message": CustomEvent<WsEnvelopeDetail>;
    "op:ws-message": CustomEvent<WsEnvelopeDetail>;
    "op:execution-update": CustomEvent<ExecutionUpdateDetail>;
  }
}

export {};
