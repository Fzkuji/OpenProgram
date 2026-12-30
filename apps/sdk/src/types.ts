/**
 * Public TypeScript types for `@openprogram/sdk`.
 *
 * Mirrors `openprogram.interfaces.sdk.events`,
 * `openprogram.interfaces.server.wire_schema`, and
 * `openprogram.runtime.execution.control.command_schema`.
 */

export type FetchLike = (
  input: string | URL | Request,
  init?: RequestInit,
) => Promise<Response>;

export interface WebSocketMessageEventLike {
  readonly data: unknown;
}

export interface WebSocketCloseEventLike {
  readonly code?: number;
  readonly reason?: string;
  readonly wasClean?: boolean;
}

export interface WebSocketLike {
  readonly readyState: number;
  send(data: string): void;
  close(code?: number, reason?: string): void;
  addEventListener(type: "open", listener: () => void): void;
  addEventListener(type: "message", listener: (event: WebSocketMessageEventLike) => void): void;
  addEventListener(type: "error", listener: (event: unknown) => void): void;
  addEventListener(type: "close", listener: (event: WebSocketCloseEventLike) => void): void;
  removeEventListener(type: "open", listener: () => void): void;
  removeEventListener(type: "message", listener: (event: WebSocketMessageEventLike) => void): void;
  removeEventListener(type: "error", listener: (event: unknown) => void): void;
  removeEventListener(type: "close", listener: (event: WebSocketCloseEventLike) => void): void;
}

export interface WebSocketConnectOptions {
  readonly headers?: Record<string, string>;
  readonly protocols?: string | string[];
}

export type WebSocketConstructorLike = new (
  url: string,
  protocolsOrOptions?: string | string[] | WebSocketConnectOptions,
) => WebSocketLike;

export type WebSocketFactory = (
  url: string,
  options: WebSocketConnectOptions,
) => WebSocketLike;

export interface ReconnectOptions {
  /** Whether to automatically reconnect when the WebSocket closes unexpectedly. Default: `true`. */
  enabled?: boolean;
  /** Maximum bounded reconnect attempts before failing with `ConnectionError`. Default: `5`. */
  maxAttempts?: number;
  /** Initial backoff delay in milliseconds. Default: `250`. */
  baseDelayMs?: number;
  /** Maximum backoff cap in milliseconds. Default: `8000`. */
  maxDelayMs?: number;
  /** Injectable timer sleep function (useful for deterministic tests). */
  sleep?: (ms: number, signal?: AbortSignal) => Promise<void>;
}

export interface OpenProgramClientOptions {
  /** Worker origin URL, e.g. `"http://127.0.0.1:18100"`. Defaults to `"http://127.0.0.1:18100"`. */
  baseUrl?: string;
  /** Owner token, paired device credential, or scoped API key (sent as `Authorization: Bearer <token>`). */
  token?: string;
  /** Default request timeout in milliseconds. Defaults to `30000`. */
  timeoutMs?: number;
  /** Extra HTTP headers merged onto every REST request and non-browser WebSocket handshake. */
  headers?: Record<string, string>;
  /** Injectable WHATWG `fetch` implementation (defaults to `globalThis.fetch`). */
  fetch?: FetchLike;
  /**
   * Injectable WebSocket constructor or factory function.
   * Defaults to `globalThis.WebSocket`.
   */
  WebSocket?: WebSocketConstructorLike | WebSocketFactory;
  /** Optional WebSocket subprotocols passed on handshake. */
  wsProtocols?: string | string[];
  /** Bounded WebSocket reconnection policy. */
  reconnect?: ReconnectOptions;
  /** Client identity name announced in `chat` frames. Defaults to `"openprogram-sdk-ts"`. */
  clientName?: string;
  /** Client identity version announced in `chat` frames. Defaults to `"0.1.0"`. */
  clientVersion?: string;
}

export interface RequestOptions {
  timeoutMs?: number;
  signal?: AbortSignal;
  headers?: Record<string, string>;
}

// ---------------------------------------------------------------------------
// Health & Server Identity
// ---------------------------------------------------------------------------

export interface HealthStatus {
  status: string;
  version?: string;
  raw: Record<string, unknown>;
}

export interface ServerHost {
  id: string;
  machine: string;
  name: string;
  system: string;
  profile?: string;
}

export interface ServerIdentity {
  name: string;
  version: string;
  protocol: number;
  capabilities: string[];
  host?: ServerHost;
}

// ---------------------------------------------------------------------------
// Sessions
// ---------------------------------------------------------------------------

export interface SessionInfo {
  id: string;
  title: string;
  agentId?: string | null;
  status: string;
  busy?: boolean;
  harness?: string;
  model?: string;
  harnessModel?: string;
  queued?: number;
  workdir?: string;
  project?: string | null;
  archived: boolean;
  createdAt: number;
  updatedAt: number;
  headId?: string | null;
  activeBranchId?: string | null;
  raw: Record<string, unknown>;
}

export interface SessionListOptions extends RequestOptions {
  scope?: "active" | "archived" | "all";
  harness?: string;
  status?: "busy" | "idle";
  query?: string;
  limit?: number;
}

export interface SessionCreateOptions extends RequestOptions {
  title?: string;
  agent?: string;
  projectId?: string;
  cwd?: string;
  harness?: string;
  model?: string;
  permissionMode?: string;
  source?: string;
}

export interface SessionDeleteResult {
  deleted: boolean;
  sessionId: string;
  raw: Record<string, unknown>;
}

export interface SessionArchiveResult {
  sessionId: string;
  archived: boolean;
  raw: Record<string, unknown>;
}

export interface SessionMessage {
  id: string;
  role: string;
  text: string;
  raw: Record<string, unknown>;
}

export interface SessionMessagesOptions extends RequestOptions {
  /** Include non-user/assistant rows if present. Default: `false` (mirrors Python SDK). */
  includeAllRoles?: boolean;
}

export interface SessionTranscriptOptions extends RequestOptions {
  headId?: string;
  startTurn?: number;
  endTurn?: number;
  last?: number;
  noTools?: boolean;
  maxChars?: number;
}

export interface SessionTranscriptResult {
  ok: boolean;
  kind: string;
  sessionId?: string;
  headId?: string | null;
  status?: string;
  transcript?: string;
  output?: string;
  raw: Record<string, unknown>;
}

export interface SessionForkOptions extends RequestOptions {
  /** Message ID to fork at (required for in-place fork; optional when `newSession: true`). */
  msgId?: string;
  /** Branch identifier to select/fork. */
  branchId?: string;
  /** When `true`, copies the conversation up to `msgId` into a new session (`POST /api/chat/branch_session`). */
  newSession?: boolean;
  /** Optional title for the copied session when `newSession: true`. */
  title?: string;
}

export interface SessionForkResult {
  sessionId: string;
  headId?: string;
  previousHeadId?: string | null;
  activeBranchId?: string | null;
  newSessionId?: string;
  ok?: boolean;
  raw: Record<string, unknown>;
}

export type SessionRewindMode = "conversation" | "code" | "code_and_conversation";

export interface SessionRewindPoint {
  msgId: string;
  text?: string;
  raw: Record<string, unknown>;
}

export interface SessionRewindPlanOptions extends RequestOptions {
  msgId: string;
  mode?: SessionRewindMode;
  restoreObserved?: string[];
}

export interface SessionRewindPlan {
  planHash: string;
  mode: SessionRewindMode;
  raw: Record<string, unknown>;
}

export interface SessionRewindOptions extends RequestOptions {
  msgId: string;
  mode?: SessionRewindMode;
  /** Plan hash from `sessions.rewindPlan(...)`. When omitted, the SDK fetches the plan automatically. */
  planHash?: string;
  /** Idempotency key for the rewind mutation. Auto-generated when omitted. */
  idempotencyKey?: string;
  restoreObserved?: string[];
}

export interface SessionRewindResult {
  status: string;
  mode: string;
  newHeadId?: string | null;
  headChanged: boolean;
  turnsReverted: number;
  userText: string;
  restoredPaths: string[];
  skipped: unknown[];
  observed: unknown[];
  marks: unknown[];
  errors: string[];
  raw: Record<string, unknown>;
}

export interface SessionRewindSwitchOptions extends RequestOptions {
  edgeId?: string;
  expectedHeadId?: string;
}

// ---------------------------------------------------------------------------
// Turns / Chat Streaming
// ---------------------------------------------------------------------------

export interface ChatAttachment {
  /** Base64-encoded payload bytes. */
  data: string;
  type?: string;
  media_type?: string;
  filename?: string;
  source_path?: string;
}

export type ApprovalScope = "once" | "session" | "always" | (string & {});

export interface TurnUsage {
  inputTokens: number;
  outputTokens: number;
  cacheReadTokens: number;
  cacheWriteTokens: number;
  requests: number;
}

export interface TurnToolCall {
  id: string;
  name: string;
  arguments: unknown;
}

export interface TurnResult {
  sessionId: string;
  text: string;
  status: "completed" | "cancelled" | (string & {});
  executionId?: string;
  msgId?: string;
  replyId?: string;
  structuredOutput?: unknown;
  toolCalls: readonly TurnToolCall[];
  usage?: TurnUsage;
  localCommand?: string;
  raw: Record<string, unknown>;
}

export interface TurnStartedEvent {
  readonly type: "turn_started";
  readonly sessionId: string;
  readonly executionId?: string;
  readonly msgId?: string;
  readonly replyId?: string;
  readonly permissionMode?: string | null;
  readonly raw: Record<string, unknown>;
}

export interface TurnStatusEvent {
  readonly type: "status";
  readonly sessionId: string;
  readonly status: string;
  readonly reason?: string | null;
  readonly statusVersion?: number;
  readonly raw: Record<string, unknown>;
}

export interface TextDeltaEvent {
  readonly type: "text_delta";
  readonly sessionId: string;
  readonly text: string;
  readonly raw: Record<string, unknown>;
}

export interface ThinkingDeltaEvent {
  readonly type: "thinking_delta";
  readonly sessionId: string;
  readonly text: string;
  readonly raw: Record<string, unknown>;
}

export interface ToolPreparingEvent {
  readonly type: "tool_preparing";
  readonly sessionId: string;
  readonly toolCallId: string;
  readonly tool: string;
  readonly phase?: string;
  readonly targetHint?: string;
  readonly bytes?: number;
  readonly lines?: number;
  readonly input?: unknown;
  readonly raw: Record<string, unknown>;
}

export interface ToolUseEvent {
  readonly type: "tool_use";
  readonly sessionId: string;
  readonly id: string;
  readonly name: string;
  readonly arguments: unknown;
  readonly raw: Record<string, unknown>;
}

export interface ToolResultEvent {
  readonly type: "tool_result";
  readonly sessionId: string;
  readonly id: string;
  readonly name: string;
  readonly output: unknown;
  readonly isError: boolean;
  readonly raw: Record<string, unknown>;
}

export interface ApprovalRequestEvent {
  readonly type: "approval_request";
  readonly sessionId: string;
  readonly id: string;
  readonly executionId: string;
  readonly waitGeneration: number;
  readonly expectedVersion: number;
  readonly tool?: string | null;
  readonly arguments?: unknown;
  readonly prompt: string;
  readonly reason: string;
  readonly detail: string;
  readonly riskLevel?: string | null;
  readonly scopes: readonly string[];
  approve(scope?: ApprovalScope): Promise<void>;
  deny(reason?: string): Promise<void>;
  readonly raw: Record<string, unknown>;
}

export interface QuestionEvent {
  readonly type: "question";
  readonly sessionId: string;
  readonly id: string;
  readonly executionId: string;
  readonly waitGeneration: number;
  readonly expectedVersion: number;
  readonly kind: string;
  readonly prompt: string;
  readonly options: readonly string[];
  readonly multi: boolean;
  readonly allowCustom: boolean;
  readonly schema: Record<string, unknown>;
  readonly questions: readonly unknown[];
  answer(value: unknown): Promise<void>;
  decline(reason?: string): Promise<void>;
  readonly raw: Record<string, unknown>;
}

export interface UsageEvent {
  readonly type: "usage";
  readonly sessionId: string;
  readonly usage: TurnUsage;
  readonly raw: Record<string, unknown>;
}

export interface TurnDoneEvent {
  readonly type: "done";
  readonly sessionId: string;
  readonly result: TurnResult;
  readonly raw: Record<string, unknown>;
}

export interface TurnErrorEvent {
  readonly type: "error";
  readonly sessionId: string;
  readonly message: string;
  readonly code?: string;
  readonly reason?: string | null;
  readonly retryable?: boolean | null;
  readonly kind?: string | null;
  readonly issues?: readonly unknown[];
  readonly raw: Record<string, unknown>;
}

export interface OtherTurnEvent {
  readonly type: "other";
  readonly sessionId: string;
  readonly kind: string;
  readonly raw: Record<string, unknown>;
}

export type TurnEvent =
  | TurnStartedEvent
  | TurnStatusEvent
  | TextDeltaEvent
  | ThinkingDeltaEvent
  | ToolPreparingEvent
  | ToolUseEvent
  | ToolResultEvent
  | ApprovalRequestEvent
  | QuestionEvent
  | UsageEvent
  | TurnDoneEvent
  | TurnErrorEvent
  | OtherTurnEvent;

export interface TurnStreamOptions {
  /** Existing session ID to continue; when omitted, a new `local_*` session ID is created. */
  sessionId?: string;
  agentId?: string;
  projectId?: string;
  /** Model override for this turn only (`"provider/model"`). */
  model?: string;
  /** Reasoning effort override for this turn only. */
  effort?: string;
  /** Permission mode override for this turn (`"ask" | "acceptEdits" | "plan" | "auto" | "bypass"`). */
  permissionMode?: string;
  /** When `false`, sends `interaction: "non-interactive"`. Default: `true` for `stream()`, `false` for `run()` unless handlers are provided. */
  interactive?: boolean;
  /** JSON schema or structured-output format payload. */
  responseFormat?: unknown;
  branchId?: string;
  noWeb?: boolean;
  attachments?: ChatAttachment[];
  maxIterations?: number;
  idempotencyKey?: string;
  clientRequestId?: string;
  /** Overall timeout in milliseconds for the turn. */
  timeoutMs?: number;
  /** Cancels the turn on the Worker and stops iteration when aborted. */
  signal?: AbortSignal;
}

export type ApprovalHandlerVerdict =
  | boolean
  | ApprovalScope
  | { approve: boolean; scope?: ApprovalScope; reason?: string };

export interface TurnRunOptions extends TurnStreamOptions {
  onText?: (delta: string) => void | Promise<void>;
  onEvent?: (event: TurnEvent) => void | Promise<void>;
  onApproval?: (request: ApprovalRequestEvent) => ApprovalHandlerVerdict | Promise<ApprovalHandlerVerdict>;
  onQuestion?: (question: QuestionEvent) => unknown | Promise<unknown>;
}

export interface TurnStream extends AsyncIterable<TurnEvent> {
  readonly sessionId: string;
  readonly clientRequestId: string;
  readonly executionId: string | undefined;
  readonly msgId: string | undefined;
  readonly status: string | undefined;
  /** Resolves with the final {@link TurnResult}; rejects on refusal, failure, disconnect, or abort. */
  result(): Promise<TurnResult>;
  /** Request cancellation of this turn on the Worker. */
  cancel(): Promise<void>;
  /** Inject live steering instructions into this running turn. */
  steer(message: string, attachments?: Record<string, unknown>[]): Promise<Record<string, unknown>>;
  /** Request pause at the next safe point. */
  pause(): Promise<Record<string, unknown>>;
  /** Resume a paused turn execution. */
  continueTurn(): Promise<Record<string, unknown>>;
}

// ---------------------------------------------------------------------------
// Approvals
// ---------------------------------------------------------------------------

export interface PendingApproval {
  waitId: string;
  executionId: string;
  kind: string;
  status: string;
  claimGeneration: number;
  expiresAt: number;
  createdAt: number;
  request: Record<string, unknown>;
  escalation?: Record<string, unknown> | null;
  remoteWorkerId?: string;
  raw: Record<string, unknown>;
}

export interface ListApprovalsOptions extends RequestOptions {
  sessionId?: string;
  executionId?: string;
  includeAll?: boolean;
}

export type ApprovalDecisionVerb = "approve" | "deny";

export interface ApprovalDecisionInput {
  decision: ApprovalDecisionVerb;
  scope?: ApprovalScope;
  reason?: string;
}

export interface ApprovalRespondOptions extends RequestOptions {
  scope?: ApprovalScope;
  reason?: string;
}

export interface ApprovalDecisionResult {
  [key: string]: unknown;
}

// ---------------------------------------------------------------------------
// Models
// ---------------------------------------------------------------------------

export interface ModelInfo {
  /** Composite model identifier accepted by `model` options (`"provider/modelId"`). */
  id: string;
  /** Bare model ID within its provider. */
  modelId: string;
  provider: string;
  name: string;
  raw: Record<string, unknown>;
}

export interface EnabledModelsResponse {
  models: ModelInfo[];
  providers: Record<string, unknown>;
  raw: Record<string, unknown>;
}

export interface ActiveModelsResponse {
  provider: string;
  current: string | null;
  models: string[];
  raw: Record<string, unknown>;
}

export interface SetModelOptions extends RequestOptions {
  provider?: string;
  sessionId?: string;
  branchId?: string;
  expectedBranchId?: string | null;
}

// ---------------------------------------------------------------------------
// Agents
// ---------------------------------------------------------------------------

export interface AgentInfo {
  id: string;
  name: string;
  default: boolean;
  builtin?: boolean;
  model?: string | null;
  revision?: number;
  updatedAt?: number;
  raw: Record<string, unknown>;
}

export interface CreateAgentOptions extends RequestOptions {
  name: string;
  id?: string;
  provider?: string;
  modelId?: string;
  thinkingEffort?: string;
}

export interface UpdateAgentOptions extends RequestOptions {
  name?: string;
  expectedRevision?: number;
  updatedAt?: number;
  [key: string]: unknown;
}

// ---------------------------------------------------------------------------
// Memory (Bi-Temporal Knowledge Graph `/v1/memories`)
// ---------------------------------------------------------------------------

export interface MemoryRecord {
  id: string;
  content: string;
  workspaceId?: string;
  memoryType?: string;
  tags: string[];
  metadata: Record<string, unknown>;
  raw: Record<string, unknown>;
}

export interface AddMemoryOptions extends RequestOptions {
  workspaceId?: string;
  userId?: string;
  agentId?: string;
  sessionId?: string;
  projectId?: string;
  memoryType?: string;
  tags?: string[];
  metadata?: Record<string, unknown>;
  validAt?: number;
  supersedesMemoryId?: string;
  triples?: unknown[];
  syncMesh?: boolean;
}

export interface ListMemoriesOptions extends RequestOptions {
  workspaceId?: string;
  userId?: string;
  agentId?: string;
  sessionId?: string;
  projectId?: string;
  memoryType?: string;
  includeInvalid?: boolean;
  limit?: number;
}

export interface UpdateMemoryOptions extends RequestOptions {
  content?: string;
  tags?: string[];
  metadata?: Record<string, unknown>;
  invalidAt?: number;
}

export interface SearchMemoryOptions extends RequestOptions {
  workspaceId?: string;
  userId?: string;
  agentId?: string;
  sessionId?: string;
  projectId?: string;
  memoryType?: string;
  tags?: string[];
  validAt?: number;
  asOfRecordedAt?: number;
  includeInvalid?: boolean;
  topK?: number;
  graphHops?: number;
}

export interface MemorySearchHit {
  memory?: Record<string, unknown>;
  score?: number;
  raw: Record<string, unknown>;
}

export interface MemoryGraphOptions extends RequestOptions {
  workspaceId?: string;
  entity?: string;
  relation?: string;
  validAt?: number;
  asOfRecordedAt?: number;
  hops?: number;
  includeInvalid?: boolean;
}

export interface ConsolidateMemoriesOptions extends RequestOptions {
  workspaceId?: string;
  similarityThreshold?: number;
  dryRun?: boolean;
}

// ---------------------------------------------------------------------------
// Workflows (`/api/workflows`)
// ---------------------------------------------------------------------------

export interface WorkflowDefinition {
  name: string;
  description: string;
  maxRetries?: number;
  defaultMaxConcurrency?: number;
  version?: string | number;
  raw: Record<string, unknown>;
}

export interface WorkflowRun {
  executionId: string;
  workflowName?: string;
  status?: string;
  sessionId?: string;
  workspaceId?: string;
  raw: Record<string, unknown>;
}

export interface ListWorkflowRunsOptions extends RequestOptions {
  status?: string;
  workflowName?: string;
  limit?: number;
}

export interface RunWorkflowOptions extends RequestOptions {
  inputData?: Record<string, unknown>;
  executionId?: string;
  sessionId?: string;
  maxConcurrency?: number;
  workspaceId?: string;
}

export interface WorkflowForkOptions extends RequestOptions {
  fromStep: string;
  overrideInput?: Record<string, unknown>;
}

export interface WorkflowCancelOptions extends RequestOptions {
  reason?: string;
}

export interface WorkflowStreamOptions extends RequestOptions {
  afterSeq?: number;
  lastEventId?: string | number;
  once?: boolean;
  closeOnTerminal?: boolean;
}

export interface WorkflowSseEvent {
  id: string | null;
  event: string;
  data: unknown;
}
