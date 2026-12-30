/**
 * `@openprogram/sdk` — zero-runtime-dependency TypeScript/JavaScript client SDK
 * for the OpenProgram Worker HTTP & WebSocket protocol.
 */

export { OpenProgramClient } from "./client.js";
export {
  AuthError,
  CommandRejectedError,
  ConnectionError,
  NotFoundError,
  OpenProgramError,
  RateLimitError,
  TimeoutError,
  TurnFailedError,
  TurnRefusedError,
  httpErrorFromStatus,
  parseRetryAfterMs,
} from "./errors.js";
export type {
  ConnectionErrorOptions,
  OpenProgramErrorOptions,
  RateLimitErrorOptions,
  TurnFailedErrorOptions,
} from "./errors.js";
export { DEFAULT_BASE_URL, DEFAULT_TIMEOUT_MS, HttpTransport } from "./http.js";
export type { HttpRequestInit, HttpTransportConfig, SseStreamInit } from "./http.js";
export { WorkerSocket, toWebSocketUrl } from "./ws.js";
export type { FrameSubscription, WireFrame, WorkerSocketConfig } from "./ws.js";
export { AgentsResource } from "./resources/agents.js";
export { ApprovalsResource } from "./resources/approvals.js";
export { MemoryResource } from "./resources/memory.js";
export { ModelsResource } from "./resources/models.js";
export { SessionsResource, extractMessageText } from "./resources/sessions.js";
export { TurnsResource } from "./resources/turns.js";
export type { TurnsResourceConfig } from "./resources/turns.js";
export { WorkflowsResource } from "./resources/workflows.js";
export type {
  ActiveModelsResponse,
  AddMemoryOptions,
  AgentInfo,
  ApprovalDecisionInput,
  ApprovalDecisionResult,
  ApprovalDecisionVerb,
  ApprovalHandlerVerdict,
  ApprovalRequestEvent,
  ApprovalRespondOptions,
  ApprovalScope,
  ChatAttachment,
  ConsolidateMemoriesOptions,
  CreateAgentOptions,
  EnabledModelsResponse,
  FetchLike,
  HealthStatus,
  ListApprovalsOptions,
  ListMemoriesOptions,
  ListWorkflowRunsOptions,
  MemoryGraphOptions,
  MemoryRecord,
  MemorySearchHit,
  ModelInfo,
  OpenProgramClientOptions,
  OtherTurnEvent,
  PendingApproval,
  QuestionEvent,
  ReconnectOptions,
  RequestOptions,
  RunWorkflowOptions,
  SearchMemoryOptions,
  ServerHost,
  ServerIdentity,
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
  SetModelOptions,
  TextDeltaEvent,
  ThinkingDeltaEvent,
  ToolPreparingEvent,
  ToolResultEvent,
  ToolUseEvent,
  TurnDoneEvent,
  TurnErrorEvent,
  TurnEvent,
  TurnResult,
  TurnRunOptions,
  TurnStartedEvent,
  TurnStatusEvent,
  TurnStream,
  TurnStreamOptions,
  TurnToolCall,
  TurnUsage,
  UpdateAgentOptions,
  UpdateMemoryOptions,
  UsageEvent,
  WebSocketCloseEventLike,
  WebSocketConnectOptions,
  WebSocketConstructorLike,
  WebSocketFactory,
  WebSocketLike,
  WebSocketMessageEventLike,
  WorkflowCancelOptions,
  WorkflowDefinition,
  WorkflowForkOptions,
  WorkflowRun,
  WorkflowSseEvent,
  WorkflowStreamOptions,
} from "./types.js";
