import type {
  CommandResult,
  EventCursor,
  ExecutionCommand,
  ExecutionSnapshot,
  RevisionChange,
  RevisionDraft,
} from "@/lib/execution/execution-debugger";
import type { WaitAnswerCommand, WaitDeclineCommand } from "@/lib/net/ws/wire.generated";

export class ExecutionApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly command?: CommandResult;

  constructor(status: number, code: string, message: string, command?: CommandResult) {
    super(message);
    this.name = "ExecutionApiError";
    this.status = status;
    this.code = code;
    this.command = command;
  }
}

type SnapshotResponse = { snapshot?: ExecutionSnapshot; data?: ExecutionSnapshot };
export type PersistedExecutionEvent = {
  sequence: number;
  execution_id: string;
  kind: string;
  execution_version: number;
  command_id?: string | null;
  payload?: Record<string, unknown>;
};

type EventsResponse = {
  snapshot?: ExecutionSnapshot;
  events?: PersistedExecutionEvent[];
  event_cursor?: EventCursor;
  recovery?: string;
};

export type RunningExecutionList = {
  items: Array<{
    kind?: string;
    started_at?: number;
    task_label?: string | null;
    /** The scheduled task whose schedule started this top-level run. */
    scheduled_task_id?: string | null;
    parent_execution_id?: string | null;
    /** Its place among all the conversation's executions, 1 for the oldest. */
    number?: number;
    /** The sub-agents it is part of, itself included when it is one, nearest first. */
    sub_agents?: string[];
    /** The asked branches its top-level run is on. */
    heads?: string[];
    execution_id?: string | null;
    snapshot?: ExecutionSnapshot;
    event_cursor?: EventCursor;
  }>;
  /** How many executions the conversation has, listed or not. */
  total?: number;
  now: number;
};

export type CheckpointInspector = {
  checkpoint_id: string;
  execution_id: string;
  revision_id: string;
  parent_checkpoint_id?: string | null;
  source_execution_version?: number;
  status_version?: number;
  safe_point?: Record<string, unknown> | null;
  frontier?: Array<{ step_id: string; status: string; contract_hash?: string }>;
  pending_inputs?: string[];
  effect_receipts?: Array<{ effect_id: string; status: string; kind?: string }>;
};

export type UnresolvedEffect = { effect_id: string; status: string; classification?: string; kind?: string | null; tool_name?: string | null; created_at?: number; updated_at?: number; dispatched_at?: number | null };

export type DebuggerStateResponse = {
  unresolved_effects?: UnresolvedEffect[];
  type?: string;
  execution_id: string;
  checkpoints?: CheckpointInspector[];
  waits?: import("@/lib/execution/execution-debugger").DurableWait[];
  drafts?: RevisionStateResponse[];
};

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let response: Response;
  try {
    response = await fetch(path, {
      ...init,
      credentials: "same-origin",
      headers: { "Accept": "application/json", ...(init?.headers || {}) },
    });
  } catch (error) {
    throw new ExecutionApiError(0, "network_error", error instanceof Error ? error.message : "Request failed");
  }
  const body = await response.json().catch(() => ({})) as Record<string, unknown>;
  if (!response.ok) {
    const command = body.command && typeof body.command === "object" ? body.command as CommandResult : undefined;
    const code = typeof body.error === "string" ? body.error : command?.rejection_code || "request_failed";
    throw new ExecutionApiError(response.status, code, code, command);
  }
  return body as T;
}

export async function getExecutionSnapshot(
  executionId: string,
  signal?: AbortSignal,
  conversationSessionId?: string | null,
): Promise<ExecutionSnapshot> {
  const body = await request<SnapshotResponse>(
    `/api/execution/${encodeURIComponent(executionId)}${conversationSessionId ? `?conversation_session_id=${encodeURIComponent(conversationSessionId)}` : ""}`,
    { signal, cache: "no-store" },
  );
  const snapshot = body.snapshot || body.data;
  if (!snapshot?.execution_id) throw new ExecutionApiError(200, "invalid_snapshot", "The execution snapshot is invalid.");
  return snapshot;
}

export interface ExecutionListQuery {
  /** How many of the newest to list beside the ones still open. */
  limit: number;
  /** Executions to list wherever they are. */
  executionIds?: readonly string[];
  /** Branches to say the membership of (execution-branches.ts). */
  heads?: readonly string[];
}

/** The conversation's open executions and as many of its others as asked for, newest first. */
export async function getSessionExecutions(sessionId: string, query: ExecutionListQuery, signal?: AbortSignal): Promise<RunningExecutionList> {
  const params = new URLSearchParams({ limit: String(query.limit) });
  for (const id of query.executionIds ?? []) params.append("execution_id", id);
  for (const head of query.heads ?? []) params.append("head", head);
  return request<RunningExecutionList>(`/api/session/${encodeURIComponent(sessionId)}/executions?${params}`, { signal, cache: "no-store" });
}

export async function getExecutionEvents(
  executionId: string,
  afterSequence: number,
  signal?: AbortSignal,
  conversationSessionId?: string | null,
): Promise<EventsResponse> {
  return request<EventsResponse>(
    `/api/execution/${encodeURIComponent(executionId)}/events?after_sequence=${Math.max(0, afterSequence)}${conversationSessionId ? `&conversation_session_id=${encodeURIComponent(conversationSessionId)}` : ""}`,
    { signal, cache: "no-store" },
  );
}

export async function getExecutionDebuggerState(
  executionId: string,
  signal?: AbortSignal,
  conversationSessionId?: string | null,
): Promise<DebuggerStateResponse> {
  return request<DebuggerStateResponse>(
    `/api/execution/${encodeURIComponent(executionId)}/debugger${conversationSessionId ? `?conversation_session_id=${encodeURIComponent(conversationSessionId)}` : ""}`,
    { signal, cache: "no-store" },
  );
}

export type WaitCommand = WaitAnswerCommand | WaitDeclineCommand;

export async function postExecutionCommand(
  command: ExecutionCommand | WaitCommand,
  signal?: AbortSignal,
  conversationSessionId?: string | null,
): Promise<CommandResult> {
  const operation = command.action.slice("execution.".length);
  const pathOperation = operation.startsWith("wait.")
    ? `wait/${operation.slice("wait.".length)}`
    : operation;
  const body = await request<Record<string, unknown>>(`/api/execution/${pathOperation}`, {
    signal,
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      ...(conversationSessionId ? { "X-OpenProgram-Session-Id": conversationSessionId } : {}),
    },
    body: JSON.stringify(command),
  });
  const commandResult = body.command && typeof body.command === "object"
    ? body.command as CommandResult
    : body as CommandResult;
  return {
    ...commandResult,
    execution: (body.execution || body.data && (body.data as Record<string, unknown>).execution) as ExecutionSnapshot | undefined,
  } as CommandResult;
}

/** Check the original command without sending its message or files again. */
export async function getExecutionCommandReceipt(
  identity: Omit<ExecutionCommand, "payload">,
  signal: AbortSignal,
  conversationSessionId: string,
): Promise<CommandResult> {
  const query = new URLSearchParams({ conversation_session_id: conversationSessionId, receipt_only: "1" });
  const { command } = await request<{
    command?: CommandResult & { execution_id: string; kind: string; expected_version: number };
  }>(`/api/execution/command/${encodeURIComponent(identity.command_id)}?${query}`, { signal, cache: "no-store" });
  if (!command || command.command_id !== identity.command_id
      || command.execution_id !== identity.execution_id || command.kind !== identity.action
      || command.expected_version !== identity.expected_version
      || !["accepted", "applying", "applied", "rejected"].includes(command.status)) {
    throw new ExecutionApiError(200, "invalid_command", "The command receipt does not match the request.");
  }
  return command;
}

/** Take back a steer that still waits for its safe point. `withdrawn` is
 *  false when the turn already has the message. */
export async function withdrawExecutionCommand(
  commandId: string,
  signal?: AbortSignal,
  conversationSessionId?: string | null,
): Promise<{ withdrawn: boolean; command: CommandResult }> {
  const body = await request<{ withdrawn?: unknown; command?: CommandResult }>(
    `/api/execution/command/${encodeURIComponent(commandId)}/withdraw`,
    {
      signal,
      method: "POST",
      ...(conversationSessionId ? { headers: { "X-OpenProgram-Session-Id": conversationSessionId } } : {}),
    },
  );
  if (!body.command || body.command.command_id !== commandId) {
    throw new ExecutionApiError(200, "invalid_command", "The command receipt is invalid.");
  }
  return { withdrawn: body.withdrawn === true, command: body.command };
}

export async function postExecutionWait(input: {
  execution_id: string;
  expected_version: number;
  wait_id: string;
  generation: number;
  outcome: "answer" | "decline";
  value?: unknown;
}): Promise<CommandResult> {
  const envelope = {
    command_id: crypto.randomUUID(),
    execution_id: input.execution_id,
    expected_version: input.expected_version,
  };
  const wait = { wait_id: input.wait_id, generation: input.generation };
  return postExecutionCommand(input.outcome === "answer"
    ? { type: "execution.command", action: "execution.wait.answer", ...envelope,
      payload: { ...wait, answer: input.value } }
    : { type: "execution.command", action: "execution.wait.decline", ...envelope,
      payload: { ...wait, reason: input.value as string | undefined } });
}

type RevisionAction =
  | "revision.draft.create"
  | "revision.draft.get"
  | "revision.draft.replace"
  | "revision.draft.discard"
  | "revision.validate"
  | "revision.approve"
  | "revision.publish";

type RevisionStateResponse = {
  editor?: RevisionDraft["editor"];
  draft?: RevisionDraft;
  validation?: RevisionDraft["validation"] | null;
  approval?: RevisionDraft["approval"] | null;
  manifest?: RevisionDraft["manifest"] | null;
  data?: RevisionStateResponse;
};

const REVISION_ROUTES: Partial<Record<RevisionAction, { path: string; method: "POST" | "PUT" }>> = {
  "revision.draft.create": { path: "/api/execution/revision/draft", method: "POST" },
  "revision.draft.replace": { path: "replace", method: "PUT" },
  "revision.draft.discard": { path: "discard", method: "POST" },
  "revision.validate": { path: "validate", method: "POST" },
  "revision.approve": { path: "approve", method: "POST" },
  "revision.publish": { path: "publish", method: "POST" },
};

/** The inspector's lists for one execution, with a checkpoint's optional fields filled. */
export function inspectionFromDebuggerState(state: DebuggerStateResponse) {
  return {
    checkpoints: (state.checkpoints || []).map((checkpoint) => ({
      ...checkpoint,
      status_version: checkpoint.status_version ?? checkpoint.source_execution_version ?? 0,
      safe_point: checkpoint.safe_point || null,
      frontier: checkpoint.frontier || [],
      effect_receipts: checkpoint.effect_receipts || [],
    })),
    unresolvedEffects: state.unresolved_effects || [],
    waits: state.waits || [],
    drafts: (state.drafts || []).map(parseRevisionState),
  };
}

export function parseRevisionState(body: RevisionStateResponse): RevisionDraft {
  const state = body.draft ? body : body.data?.draft ? body.data : body;
  const draft = state.draft;
  if (!draft?.draft_id) {
    throw new ExecutionApiError(200, "invalid_draft", "The revision draft response is invalid.");
  }
  // The service returns draft, validation, approval, and manifest as one
  // canonical state. Keep that state together for the debugger projection.
  const validation = state.validation as (Record<string, unknown> & {
    report?: Record<string, unknown>;
  }) | null | undefined;
  const approval = state.approval as Record<string, unknown> | null | undefined;
  const manifest = state.manifest as Record<string, unknown> | null | undefined;
  return {
    ...draft,
    status: draft.status === "discarded" ? "discarded"
      : manifest ? "published"
        : (approval?.status === "approved" || approval?.status === "not_required") ? "approved"
          : validation ? "validated" : draft.status,
    validation: validation
      ? {
        validation_id: typeof validation.validation_id === "string" ? validation.validation_id : undefined,
        report_ref: String(validation.validation_id || ""),
        report_hash: String(validation.report_hash || ""),
        reusable_steps: Array.isArray(validation.report?.reusable_steps) ? validation.report.reusable_steps as string[] : [],
        affected_steps: Array.isArray(validation.report?.affected_steps) ? validation.report.affected_steps as string[] : [],
        error_code: typeof validation.report?.error_code === "string" ? validation.report.error_code : null,
      }
      : draft.validation,
    approval: approval
      ? {
        approval_id: typeof approval.approval_id === "string" ? approval.approval_id : undefined,
        approval_ref: String(approval.approval_id || ""),
        policy_version: String(approval.policy_version || ""),
      }
      : draft.approval,
    editor: state.editor as RevisionDraft["editor"] ?? draft.editor,
    manifest: manifest
      ? {
        manifest_id: typeof manifest.manifest_id === "string" ? manifest.manifest_id : undefined,
        revision_id: String(manifest.revision_id || ""),
        content_hash: String(manifest.content_hash || ""),
        compatible_checkpoint_id: typeof manifest.compatible_checkpoint_id === "string" ? manifest.compatible_checkpoint_id : undefined,
        proof_hash: typeof manifest.proof_hash === "string" ? manifest.proof_hash : undefined,
      }
      : draft.manifest,
  };
}

/** Submit exactly one canonical revision envelope over the REST transport. */
export async function postRevisionDraftCommand(input: {
  execution_id: string;
  action: RevisionAction;
  draft_id?: string;
  expected_draft_version?: number;
  payload?: Record<string, unknown>;
}): Promise<RevisionDraft> {
  const draftId = input.draft_id ? encodeURIComponent(input.draft_id) : "";
  if (input.action === "revision.draft.get") {
    if (!draftId) throw new ExecutionApiError(400, "invalid_command", "A draft id is required.");
    const body = await request<RevisionStateResponse>(
      `/api/execution/${encodeURIComponent(input.execution_id)}/revision/draft/${draftId}`,
      { method: "GET", cache: "no-store" },
    );
    return parseRevisionState(body);
  }
  if (input.action !== "revision.draft.create" && !draftId) {
    throw new ExecutionApiError(400, "invalid_command", "A draft id is required.");
  }
  if (input.action !== "revision.draft.create" && input.expected_draft_version == null) {
    throw new ExecutionApiError(400, "invalid_draft_version", "A draft version is required.");
  }
  const route = REVISION_ROUTES[input.action];
  if (!route) throw new ExecutionApiError(400, "invalid_command", "The revision action is invalid.");
  const path = route.path.startsWith("/")
    ? route.path
    : `/api/execution/revision/draft/${draftId}/${route.path}`;
  const command = {
    type: "revision.draft" as const,
    action: input.action,
    execution_id: input.execution_id,
    ...(input.action === "revision.draft.create" ? {} : { draft_id: input.draft_id }),
    expected_draft_version: input.expected_draft_version ?? 0,
    payload: input.payload ?? {},
  };
  const body = await request<RevisionStateResponse>(path, {
    method: route.method,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(command),
  });
  return parseRevisionState(body);
}

export function createRevisionDraft(input: {
  execution_id: string;
  source_checkpoint_id: string;
  changes?: RevisionChange[];
  frontier_mapping?: Array<Record<string, unknown>>;
  preparation?: { instructions: string; rationale?: string };
}): Promise<RevisionDraft> {
  return postRevisionDraftCommand({
    ...input,
    action: "revision.draft.create",
    expected_draft_version: 0,
    payload: {
      source_checkpoint_id: input.source_checkpoint_id,
      ...(input.preparation ? { preparation: input.preparation } : { changes: input.changes, frontier_mapping: input.frontier_mapping }),
    },
  });
}

