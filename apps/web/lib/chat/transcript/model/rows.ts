/** One row of a transcript as a client holds it: what the server sends
 *  (wire-types.generated.ts) and the fields a client sets on it. */
import type {
  AudioAttachment,
  AudioTranscription,
  AudioTranscriptionStatus,
  CallReason,
  CallState,
  RowKind,
  RowOrigin,
} from "./wire-types.generated.ts";

export type { AudioAttachment, AudioTranscription, AudioTranscriptionStatus };

export type MessageStatus =
  | "pending"
  | "streaming"
  | "running"
  | "paused"
  | "cancelling"
  | "done"
  | "completed"
  | "error"
  | "cancelled"
  | "interrupted";

/** One finished agent in a background-agent notice. */
export interface NoticeItem {
  /** report: a sub-agent's report is in context; reply: a branch
   *  answered a message; idle: a watched branch went idle; stalled: a
   *  sub-agent has had no activity for a while and is still running;
   *  returned: a message was given back, and `message` says why. */
  kind: "report" | "reply" | "idle" | "stalled" | "returned";
  name: string;
  failed: boolean;
  status?: string;
  reason?: string;
  address: string;
  /** The line that starts this agent's part of the notice text. */
  line: string;
  message?: string;
  message_zh?: string;
}

/** The reply moved to another of the provider's credentials before it
 *  started (a rate limit, a spent quota, a refused key): which one it left,
 *  which one it uses, and why. Shown as one muted line over the reply. */
export interface CredentialNotice {
  to: string;
  from: string;
  /** rate_limit | quota | auth | model */
  cause?: string;
}

/** An automatic retry the reply is waiting on (chat-turn-visual-spec.html §1). */
export interface RetryStatus {
  attempt: number;
  maxAttempts?: number;
  /** transport | network_wait | output_limit | incomplete_response |
   *  credential_wait | a structured-output issue code */
  reason?: string;
  /** credential_wait: the credential the request waits for. */
  waitingFor?: string;
  /** Wait before the next attempt, counted from `receivedAt`. */
  delayMs?: number;
  /** What failed, one short line. */
  error?: string;
  /** When the client received the notice (ms since epoch). */
  receivedAt?: number;
}

/** What a failed reply's `errorCause` carries (`errors.failure_cause`). */
export interface FailureCause {
  cause?: "quota_exhausted" | "invalid_key" | "not_available" | "unreachable" | string;
  http_status?: number | null;
  provider?: string | null;
  limit?: string | null;
  resets_at?: number | null;
  account?: string | null;
  other_limits?: { label: string; left_fraction: number | null; resets_at: number | null }[];
}

export interface McpAppCsp {
  connect_domains?: string[];
  resource_domains?: string[];
  frame_domains?: string[];
  base_uri_domains?: string[];
}

/** The block's `mcp_app`: what the Server read for the call's view. */
export interface McpAppPayload {
  server: string;
  tool: string;
  resource_uri: string;
  html: string;
  csp?: McpAppCsp;
  prefers_border?: boolean;
  /** The call's MCP `CallToolResult`, as the server returned it. */
  tool_result?: Record<string, unknown>;
}

export interface GoalVerification {
  id: string;
  status: "pending" | "met" | "unmet" | "unavailable";
  reason?: string;
  requirements?: { id: string; text?: string; verdict?: string; reason?: string; evidence?: string[] }[];
}

/** A pasted span of a user message (lib/chat/send/paste-elements.ts). */
export interface PastedTextElement {
  /** Distance from the end of the message to the span start. */
  tail_start: number;
  /** Distance from the end of the message to the span end. */
  tail_end: number;
  label: string;
  /** First characters of the span, to verify the offsets still match. */
  head: string;
}

export interface TreeNode {
  id?: string;
  type?: string;
  name?: string;
  status?: string;
  inputs?: Record<string, unknown>;
  outputs?: unknown;
  elapsed_ms?: number;
  children?: TreeNode[];
  node_type?: string;
  _in_progress?: boolean;
  [k: string]: unknown;
}

export interface ChatMsg {
  id: string;                  // msg_id from server, or local generated for user msgs
  role: "user" | "assistant" | "system";
  content: string;             // final assistant text / user text
  /** User turns: pasted spans shown collapsed (lib/chat/send/paste-elements.ts). */
  pastedElements?: PastedTextElement[];
  /** User turns: structured audio attachments with playback path and transcription state. */
  audioAttachments?: AudioAttachment[];
  /** An always-on report posted as a message: its id, kind, where it came
   *  from and title. Older reports have no title. */
  reportId?: string;
  reportKind?: string;
  reportSource?: string;
  reportTitle?: string;
  /** Event-divider rows (compaction / snip / a part the log lost). Other system rows omit this. */
  kind?: "compaction" | "snip" | "event" | "unreadable";
  /** ``card`` = fold summary at the covered segment; ``event`` = execution marker. */
  slot?: "card" | "event";
  /** Covered-message count on reconstructed compaction rows. */
  summarisedCount?: number;
  tokensBefore?: number;
  tokensAfter?: number;
  /** Reasoning tokens streamed under a collapsible "Thinking" block. */
  thinking?: string;
  /** Live status for an automatic retry within this assistant turn. */
  retryStatus?: RetryStatus;
  /** Credential switches this reply made before it started: live from the
   *  stream, then stored with the reply (``credential_notices``). */
  credentialNotices?: CredentialNotice[];
  /** The model that wrote this reply, ``provider/model``: what Auto chose
   *  for the message, or the model picked by name. */
  modelRef?: string;
  /** Why Auto chose the model of this reply (openprogram/models/listing/auto_model.py). */
  autoChoice?: { tier: string; why: string };
  /** The models that failed before the reply started, in the order they were tried. */
  modelSwitch?: { model: string; reason: string }[];
  status?: MessageStatus;
  function?: string;           // if this is a direct function run
  display?: "runtime" | "normal";
  /** Transient request from a newly completed foreground reply; history never sets it. */
  autoPreviewFiles?: boolean;
  goalVerification?: GoalVerification;
  /** Pass-through of metadata.source from the server so the client
   *  can distinguish "real user typed" vs internal synthetic turns
   *  (job_followup, merge_turn, agent_spawn). */
  source?: string;
  /** On a job_followup notice: one entry per agent it reports
   *  (agent/job/notices.py ``notice_items``). */
  notice?: NoticeItem[];
  /** What started a runtime turn: "restart" for the turn that carries on
   *  work a worker restart cut off (turn_runtime/prep.py), "limit_reset"
   *  for the one that goes on after a usage limit reset. */
  trigger?: "restart" | "limit_reset";
  /** User rows: the message that set a Goal (``/goal <objective>``); the
   *  bubble labels it Goal. Its content is the objective alone. */
  startsGoal?: boolean;
  /** Said to Live Control, or done by its task; on the reply of a task, how a look at the screen found it. */
  live_control?: { session: string };
  /** User rows: the message went to several models. `id` is the first one's
   *  message, which alone names the `columns` and the one `taken` over
   *  (lib/chat/compare/compare-models.ts). */
  compare?: { id: string; columns?: { model: string; effort?: string }[]; taken?: number };
  /** On a reply a restart cut off: the reply that continues it, which
   *  draws both (lib/chat/transcript/restart-continuation.ts). */
  continuedBy?: string;
  /** The person who sent a channel message (a group holds several). */
  speaker?: { id?: string; display?: string };
  /** User message injected into an already-running agent turn. */
  steering?: boolean;
  /** Rendered at an ordered boundary inside this reply, not twice. */
  steeringReplyId?: string;
  /** Which branch of the row dispatch this row takes: the server's word on
   *  its rows, the local writer's on a local row. Every row carries one. */
  rowKind: RowKind;
  /** Server rows, on a card or child of a reply: the block that owns it, null when none does. */
  blockId?: string | null;
  /** Server rows: the compaction card that folds this row. */
  coveredBy?: string;
  /** Server rows, on user rows: who wrote it. */
  origin?: RowOrigin;
  /** The send this row belongs to: a local row names its own, a server row the one it answers. */
  clientRequestId?: string;
  /** Local rows only: where the row is drawn, since it belongs to no turn. */
  localAnchor?: "tail" | { afterRowId: string };
  /** Server rows, on a continuation: the replies a restart cut, oldest first. */
  continues?: string[];
  /** Pass-through of the wire ``predecessor`` (conversation-chain
   *  edge) so we can correlate internal-source msgs (e.g.
   *  job_followup) and runtime/attach rows with the turn they hang
   *  off. Runtime + attach rows are written with ``predecessor``
   *  only and no ``caller`` (see turn_runtime/slash_actions.py), so this really is
   *  the right edge here despite the historical field name. */
  calledBy?: string;
  /** When this user msg is the root of a spawned sub-branch, points
   *  back at the main-lane turn (LLM reply) that called task() to
   *  create it. Frontend renders a "Spawned from" card at the top
   *  of the sub branch so the user can switch back. */
  spawnedFrom?: { callerId: string; label?: string; sessionId?: string };
  timestamp?: number;
  /** When a reply ended, in seconds, however it ended. `timestamp` is when
   *  the row was made, which for a reply is its start. */
  finishedAt?: number;
  attempts?: { content: string; timestamp: number; tree?: TreeNode; usage?: unknown }[];
  current_attempt?: number;
  /** Server response type — "result" / "error". Drives the runtime
   *  block's error styling and the assistant bubble's error branch. */
  rawType?: string;
  /** Structured error taxonomy (on a failed turn) — categorical reason,
   *  whether it's retryable, and a server retry hint. Lets the bubble
   *  render an actionable error. See
   *  docs/design/providers/reliability/error-taxonomy-propagation.md. */
  /** Failure detail is separate from the partial reply text. */
  errorDetail?: string;
  /** What happened, in one sentence; none where only the detail says it. */
  errorHeadline?: string;
  errorHeadlineZh?: string;
  errorReason?: string;
  errorRetryable?: boolean;
  errorRetryAfterS?: number;
  /** Which limit or refusal stopped the reply (`errors.failure_cause`):
   *  a spent quota names its provider, limit, reset and the key's other
   *  limits, and draws the spent-quota card. */
  errorCause?: FailureCause | null;
  /** Stream position (`seq` of the reply's stream events) this row's
   *  content reflects; later events apply on top, earlier ones are dropped. */
  streamSeq?: number;
  /** Execution tree captured with a function result, rendered inside the
   *  runtime block. */
  contextTree?: TreeNode;
  /** Provider usage for the runtime block footer. Opaque — passed
   *  straight to `formatUsageFooterLabel`. */
  usage?: unknown;
  /** Exact committed file-mutation summary embedded on the assistant node.
   *  Historical transcripts render the file card from this field without
   *  issuing one WS request per message. */
  turnFiles?: TurnFileSummary;
  /** Persisted single-turn history state; enables Redo after reload. */
  reverted?: boolean;
  /** On a user message: when its turn was pinned as a chapter (epoch
   *  seconds, from the node's ``metadata.chapter.pinned_at``). Unset when
   *  the turn is not pinned. The message rail tints a pinned turn's tick
   *  in the theme accent. */
  chapterPinnedAt?: number;
  /** Sibling-version navigator state (the `< N/M >` strip). Populated
   *  from a loaded conversation when the turn has been retried/edited;
   *  the prev/next ids are what `/api/chat/checkout` targets. */
  siblingIndex?: number;
  siblingTotal?: number;
  prevSiblingId?: string;
  nextSiblingId?: string;
  /** Peer-session attach pointer — present on assistant rows whose
   *  ``function === "attach"``. Drives the AttachCard rendering +
   *  drawer open behavior. */
  attach?: {
    /** The tool call that started this agent, when its writer recorded it. */
    tool_call_id?: string;
    session_id?: string;
    head_id?: string;
    label?: string;
    prompt?: string;
    /** True for user-triggered attaches (right-rail Branches → Attach
     *  to). False/undefined for auto-attaches written by /task spawns.
     *  The card surfaces this to explain "I'm a staged reference, not
     *  an executed call". */
    manual?: boolean;
    /** Async-job lifecycle status. Set when the attach was written
     *  by a /task --async / JobRunner spawn — moves through pending
     *  → running → completed / errored / cancelled. Drives the
     *  status pill in the attach card so the user can see whether
     *  the embedded content is finalised. */
    status?: "pending" | "queued" | "running" | "cancelling" | "completed"
      | "errored" | "cancelled";
    /** Cross-reference to the Job entity that owns this attach. */
    job_id?: string;
    /** Canonical execution identity and optimistic-concurrency version. */
    execution_id?: string;
    status_version?: number;
    /** What the finished agent used, with the agents it started: seconds,
     *  tool calls, tokens and cost in USD (null when a price is unknown). */
    usage?: {
      duration_s?: number | null;
      tool_calls?: number | null;
      tokens?: number | null;
      cost_usd?: string | null;
    };
    /** How the agent ended, in the result block's words, and why a limit
     *  or the person stopped it. */
    result_status?: "completed" | "failed" | "stopped" | "stalled";
    result_reason?: string;
    /** What an agent with its own worktree changed there. */
    files?: { count: number; branch?: string; dirty?: boolean };
  };
  /** Which agent produced this turn. Same-session multi-agent: a
   *  conversation can have N agents writing branches in the same
   *  session repo; the UI uses this to colour / label / avatar
   *  each turn by author. */
  agentId?: string;
  /** Runtime-block child rows belonging to this assistant turn (LLM-
   *  issued Agent method calls — gui_agent).
   *  The server projection nests them (transcript/children.py) so the
   *  parent assistant bubble renders them INSIDE its own card instead
   *  of as standalone top-level rows. Top-level MessageList skips any row
   *  that lives here. Only assistant rows ever populate this. */
  runtimeChildren?: ChatMsg[];
  /** A runtime child's tool call, when its record names one. */
  toolCallId?: string;
  /** Spawned/attach cards anchored to this assistant turn（在哪调用就
   *  画在哪）: each row records a task() spawn made DURING this turn.
   *  The bubble renders each card right after the tool block that
   *  spawned it (the block its blockId names), i.e. thinking →
   *  tool call → Spawned card → … → final text. The server projection
   *  nests them; rows living here are skipped at the top level. */
  attachCards?: ChatMsg[];
  /** caller 链折出来的调用树（agent 调函数的层级，TNode 形状）：
   *  时间线的 FunctionStep 按工具名 FIFO 认领并递归渲染。 */
  callRoots?: Array<Record<string, unknown>>;
  /** Ordered LLM blocks (thinking / text / tool) in the order the
   *  model emitted them. When present, the assistant bubble renders
   *  block-by-block so tool cards / RuntimeBlocks land at the exact
   *  position in the LLM output where the tool was called, instead
   *  of all stacked at the bottom. Tool blocks with an agentic name
   *  (gui_agent) claim entries from
   *  ``runtimeChildren`` in order — the runtime rows carry no
   *  ``tool_call_id`` back-reference. */
  blocks?: AssistantBlock[];
}

export interface TurnFileSummaryFile {
  path: string;
  op: string;
  added: number | null;
  removed: number | null;
  binary?: boolean;
  diff_state?: string;
  recoverability?: string;
  unavailable_reason?: string | null;
  /** What the turn did to this file was undone by itself. */
  reverted?: boolean;
}

export interface TurnFileSummary {
  version: number;
  files: TurnFileSummaryFile[];
  file_count: number;
  added: number | null;
  removed: number | null;
  recoverability?: "exact" | "unavailable";
  /** Set by the chat, never the server: the list includes files from a part
   *  of a restart-joined reply other than the last. Undo and the server's
   *  file list work on one turn, so neither can stand for this list. */
  spansTurns?: boolean;
}

/** A source the provider cited for a span of a text block. `start`/`end`
 *  are character offsets into the block's text, null when unknown. */
export interface Citation {
  url: string;
  title?: string | null;
  start?: number | null;
  end?: number | null;
}

export interface AssistantBlock {
  /** "restart" marks where a worker restart cut the reply off. */
  type: "thinking" | "text" | "tool" | "steering" | "restart";
  /** Server rows: this block's stable id and its stored position. */
  id?: string;
  index?: number;
  timestamp?: number;
  /** thinking / text payload */
  text?: string;
  /** tool block fields */
  tool?: string;
  tool_call_id?: string;
  input?: string;
  result?: string;
  truncated?: boolean;
  total_bytes?: number;
  /** Tool block: the agent loop bounded the result for the model; the card
   *  shows the head of the tool's own output and this says how long the
   *  whole output is. "View full output" reads the saved file. */
  full_output?: { total_lines?: number; total_chars?: number; shown_chars?: number };
  message_id?: string;
  node_id?: string;
  is_error?: boolean;
  /** Tool block: the provider ran this call itself (provider web search). */
  provider_executed?: boolean;
  /** Tool block: the MCP tool's interactive view, drawn in the call's card
   *  (lib/chat/mcp-apps/bridge.ts). */
  mcp_app?: McpAppPayload;
  /** Text block: sources the provider cited for this text. */
  citations?: Citation[];
  outcome?: string;
  /** Tool block: the state of the call, which every one here has
   *  (turn-rows.ts), and the words for it are in call-state.ts. */
  state?: CallState;
  /** What the call waits for, or why it did not run. */
  reason?: CallReason;
  /** What the person who declined the call said. */
  note?: string;
  /** The task and step this block was done for, stamped by the runtime from
   *  its position in the reply (lib/chat/transcript/task-blocks.ts). */
  task?: string;
  step?: string;
}
