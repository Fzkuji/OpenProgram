import WebSocket from 'ws';
import { createHistoryFragmentDecoder } from '../../../web/lib/chat/transcript/model/history-fragments.ts';
import type { WireTurn } from '../../../web/lib/chat/transcript/model/history-window.ts';
import type { Since, TranscriptUpdate, Window } from '../../../web/lib/chat/transcript/model/wire-types.generated.ts';
import type { ThinkingEffort } from '../screens/repl/types.js';
import { language } from '../i18n.js';
import { backendAuthHeaders, isBackendUrl, renewBackendToken } from '../utils/backend.js';
import type {
  CancelRequestCommand,
  ChatAckFrame,
  ChatCommand,
  ChatRefusalFrame,
  CommandUpdate,
  EventCursor,
  ExecutionCommand,
  ExecutionCommandUpdatedFrame,
  QuestionAskedFrame,
  QuestionRejectedFrame,
  QuestionRepliedFrame,
  ServerIdentity,
  TurnErrorFrame,
  TurnResultFrame,
  ChatWaitingFrame,
  WaitingMessageCommand,
  WaitingMessages,
  WaitingMessagesFrame,
} from './wire.generated.js';

/**
 * The permission tiers — must match the backend VALID_PERMISSION
 * (runtime/permissions/modes.py) and the web Mode menu (use-permission-mode.ts):
 * bypass, auto (the default), ask, plan.
 * acceptEdits is an unused option kept valid for stored conversations;
 * the picker lists it only while it is the current mode.
 */
export type PermissionMode = 'ask' | 'acceptEdits' | 'plan' | 'auto' | 'bypass';

/** What this client sends. The commands of the wire definition come from
 *  `wire.generated.ts`; the others are typed here. */
export type WsRequest = (ChatCommand & ReadsTurns) | (Command & { request_id?: string });

/** Said by a read and by a message: this client takes conversations as turns
 *  and their changes as numbered updates, as the Web does. */
interface ReadsTurns { history_version?: 3 }

type Command =
  | ExecutionCommand
  | CancelRequestCommand
  | Omit<WaitingMessageCommand, 'request_id'>
  // Without a mode it reads. A branch that is not named is the selected one.
  | { action: 'set_permission'; session_id: string; request_id: string; branch_id?: string; mode?: never }
  | ({ action: 'set_permission'; session_id: string; request_id: string; mode: PermissionMode; expected_version: number }
    & ({ branch_id: string } | { expected_branch_id: null }))
  | { action: 'stats' }
  | { action: 'set_attended'; session_id: string; attended: boolean }
  | { action: 'list_models' }
  | { action: 'switch_model'; model: string; provider?: string; session_id?: string }
  | { action: 'list_agents' }
  | { action: 'add_agent'; agent: Record<string, unknown> }
  | { action: 'delete_agent'; id: string }
  | { action: 'set_default_agent'; id: string }
  | { action: 'list_sessions'; include_archived?: boolean }
  | { action: 'get_running_sessions' }
  | { action: 'list_jobs'; session_id?: string }
  | { action: 'get_job'; job_id: string }
  // Without a page key it is the read of the conversation with its newest turns.
  // With `since` its answer names the rows that are as this client holds them.
  | ({ action: 'load_session'; session_id: string; request_id: string; history_before?: string; history_latest?: true; since?: Since } & ReadsTurns)
  | { action: 'close_view'; session_id: string; view: string }
  // With `unless_open` a private chat stays while another window or terminal shows it.
  | { action: 'delete_session'; session_id: string; unless_open?: true }
  | { action: 'set_window_hidden'; hidden: boolean }
  | { action: 'mark_session_read'; session_id?: string }
  | { action: 'private_chats_open'; session_ids: string[] }
  | { action: 'search_messages'; query: string; limit?: number; agent_id?: string }
  | { action: 'list_channel_accounts' }
  | { action: 'add_channel_account'; channel: string; account_id: string; credentials: Record<string, string> }
  | { action: 'list_channel_bindings' }
  | { action: 'add_binding'; binding: Record<string, unknown> }
  | { action: 'remove_binding'; index: number }
  | { action: 'list_session_aliases' }
  | {
      action: 'attach_session';
      channel: string;
      account_id: string;
      // Mirrors server.py:attach_session — session_id + peer_kind +
      // peer_id are the fields the handler actually reads. Older
      // call sites passed `peer` / `conversation_id` which the
      // server silently dropped.
      session_id: string;
      peer_kind?: 'direct' | 'group' | 'channel';
      peer_id: string;
      // Legacy fields kept optional so unmigrated callers compile.
      peer?: string;
      conversation_id?: string;
    }
  | { action: 'detach_session'; channel: string; account_id: string; peer: string }
  | { action: 'get_settings'; session_id?: string }
  | { action: 'set_setting'; key: string; value: unknown }
  | { action: 'set_sandbox'; session_id: string; branch_id?: string; sandbox_enabled?: boolean | null; request_id?: string }
  | { action: 'rename_session'; session_id: string; title?: string }
  | { action: 'list_projects'; session_id?: string }
  | { action: 'list_machines' }
  | { action: 'move_session_to_project'; session_id: string; project_id: string }
  | { action: 'list_worktrees'; session_id?: string | null; status?: string }
  | { action: 'merge_worktree'; worktree_id: string; strategy?: string; delete_branch?: boolean; commit_pending?: boolean; message?: string }
  | { action: 'discard_worktree'; worktree_id: string; force?: boolean; delete_branch?: boolean }
  | { action: 'keep_worktree'; worktree_id: string }
  | { action: 'sandbox'; session_id?: string }
  | { action: 'compact'; session_id: string }
  // Answered beside the conversation's turn and not kept (`side_question_answer`).
  | { action: 'side_question'; session_id: string; question: string; earlier: Array<{ question: string; answer: string }>; question_id?: string }
  | { action: 'side_question'; session_id: string; stop: string }
  // One message answered by several models (websocket_actions/compare.py). Without `message_id`: the newest comparison.
  | { action: 'compare_options'; session_id?: string }
  | { action: 'compare_state'; session_id: string; message_id?: string; texts?: boolean }
  | { action: 'compare_stop'; session_id: string; message_id: string; column?: number }
  | { action: 'compare_retry' | 'compare_take'; session_id: string; message_id: string; column: number }
  // Each is answered by a frame of its own name (websocket_actions/pull_requests.py).
  | { action: 'git_pull_requests'; path: string; machine_id?: string; which?: string; after?: string }
  | { action: 'git_pull_request'; path: string; machine_id?: string; number: number }
  | { action: 'git_pull_request_repair'; path: string; machine_id?: string; number: number; on: boolean; session_id?: string }
  | { action: 'git_pull_request_merge'; path: string; machine_id?: string; number: number; method: string; head: string; when_ready?: boolean; cancel?: boolean; queue?: boolean }
  | { action: 'git_pull_request_review'; path: string; machine_id?: string; number: number; verdict: 'approve' | 'unapprove'; head: string; body: string }
  | { action: 'git_pull_request_ready'; path: string; machine_id?: string; number: number; draft: boolean }
  | { action: 'git_pull_request_update'; path: string; machine_id?: string; number: number; head: string }
  | { action: 'git_pull_request_changes'; path: string; machine_id?: string; number: number; page?: number }
  | { action: 'git_pull_request_state'; path: string; machine_id?: string; number: number; open: boolean }
  | { action: 'get_run_state'; session_id: string; request_id?: string }
  | { action: 'operation.cancel'; session_id: string; op_id: string }
  // An omitted head_msg_id refers to the checked-out branch.
  | { action: 'list_branches'; session_id: string; include_graph?: boolean; graph_visible?: boolean }
  | { action: 'checkout_branch'; session_id: string; head_msg_id: string }
  | { action: 'rename_branch'; session_id: string; name: string; head_msg_id?: string; expected_branch_id?: string }
  | { action: 'auto_name_branch'; session_id: string; head_msg_id?: string; expected_branch_id?: string }
  | { action: 'delete_branch'; session_id: string; head_msg_id?: string; expected_branch_id?: string }
  | { action: 'revert_turn'; session_id: string; msg_id: string; idempotency_key?: string }
  | { action: 'reapply_turn'; session_id: string; msg_id: string; idempotency_key?: string }
  | { action: 'turn_history_state'; session_id: string; assistant_msg_id: string }
  | { action: 'execution.replay'; execution_id: string; after_sequence: number };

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
  };
  reservation?: Record<string, unknown> | null;
}

export interface JobResourceView {
  job_id: string;
  execution_id?: string;
  project_id?: string;
  session_id?: string;
  parent_execution_id?: string | null;
  status_version?: number;
  capabilities?: {
    pause: boolean; step: boolean; steer: boolean; fork: boolean; retry: boolean;
    safe_point_kinds: string[]; state_schema_version: number | null;
  };
  checkpoint_head_id?: string | null;
  event_cursor?: EventCursor;
  execution?: Record<string, unknown>;
  resource?: JobResource | null;
  status: string;
}

export interface JobRow {
  id: string;
  execution_id?: string;
  status: string;
  status_version?: number;
  subject?: string;
  parent_session_id?: string;
  resource?: JobResourceView;
  [key: string]: unknown;
}

/** Which run a frame speaks of. Its fields are compared one by one, so a
 *  frame that names only some of them still identifies its turn. */
export interface RunIdentity {
  session_id: string;
  reply_id?: string;
  assistant_msg_id?: string;
  client_request_id?: string;
  msg_id?: string;
  execution_id?: string;
  status_version?: number;
  branch_id?: string;
  run_seq?: number;
}

/** Which conversation and branch a frame of a running turn belongs to. */
interface TurnFrame {
  session_id?: string;
  /** The branch the turn runs on. */
  branch_id?: string;
  /** The send it answers, when no `chat_ack` does. */
  client_request_id?: string;
  /** The computer the turn runs on, when it is another one. */
  machine_id?: string;
}

/** A step of a turn's stream. */
export interface StreamStep extends TurnFrame {
  type: 'stream_event';
  event?: {
    type?: string;
    text?: string;
    /** tool_progress: the same words in Chinese, where the tool has them. */
    text_zh?: string;
    /** text: the blank line the reply's flat text takes before this delta,
     *  on the frame that opens a passage after a tool call. */
    separator?: string;
    tool?: string;
    input?: string;
    result?: string;
    is_error?: boolean;
    tool_call_id?: string | null;
    full_output?: { total_lines?: number | null } | null;
    /** structured_output_retry */
    attempt?: number;
    next_attempt?: number;
    issues?: Array<Record<string, unknown>>;
  };
  /** Text and thinking: the row and block the delta belongs to, and its place in it. */
  row_id?: string;
  item_id?: string;
  item_index?: number;
  offset?: number;
}

/** A slash command answered without a turn. */
interface LocalCommandReply extends TurnFrame {
  type: 'local_command';
  command?: string;
  content?: string;
  /** Beside `content` in a notice that goes to every client; a reply is in this client's language. */
  content_zh?: string;
}

export interface ContextStats extends TurnFrame {
  type: 'context_stats';
  chat?: { input_tokens?: number; output_tokens?: number };
  context_window?: number | null;
  model?: string;
}

export interface CompactionStep extends TurnFrame {
  type: 'compaction_started' | 'compaction_finished' | 'compaction_failed';
  code?: string;
  error?: string | null;
  no_op?: boolean;
  user_initiated?: boolean;
  cancelled?: boolean;
  tokens_before?: number | null;
  tokens_after?: number | null;
  summarised_count?: number | null;
  /** The foreground operation a /compact runs as (`operation.cancel`). */
  op_id?: string;
}

/** The `chat_response` frames the wire definition does not have yet. */
interface TurnProgressFrame {
  type: 'chat_response';
  data: StreamStep | LocalCommandReply | ContextStats | CompactionStep
    | (TurnFrame & { type: 'status' | 'user_message'; content?: string });
}

export type ChatResponseFrame = TurnResultFrame | TurnErrorFrame | ChatRefusalFrame | TurnProgressFrame;
export type ChatResponseData = ChatResponseFrame['data'];

export interface EventEnvelope {
  type: 'event';
  event: string;
  data: Record<string, unknown>;
}

export interface AgentsListEnvelope {
  type: 'agents_list';
  data: Array<{ id: string; name: string; model?: string; default?: boolean; [k: string]: unknown }>;
}

export interface SessionsListEnvelope {
  type: 'sessions_list';
  data: Array<{
    id: string; title?: string; agent_id?: string; created_at?: number;
    source?: string; peer_display?: string; [k: string]: unknown;
  }>;
  /** Sent to every client when much changed at once, with the first page only. */
  broadcast?: boolean;
}

export interface ChannelBindingsEnvelope {
  type: 'channel_bindings';
  data: Array<{
    agent_id?: string;
    match?: { channel?: string; account_id?: string; peer?: string };
  }>;
}

export interface SessionAliasesEnvelope {
  type: 'session_aliases';
  // Server returns rows verbatim from session_aliases.json — peer is
  // the nested ``{kind, id}`` object, not a flat string. Older code
  // assumed a string and string-coerced the dict to "[object Object]"
  // when rendering, which silently broke the alias listing. Type the
  // shape the server actually emits so the TUI matches reality.
  data: Array<{
    channel?: string;
    account_id?: string;
    peer?: { kind?: string; id?: string };
    agent_id?: string;
    session_id?: string;
    created_at?: number;
  }>;
}

export interface SessionAliasRow {
  channel?: string;
  account_id?: string;
  peer?: { kind?: string; id?: string };
  agent_id?: string;
  session_id?: string;
  created_at?: number;
}

/**
 * Server-pushed notification that a session alias mutation just
 * landed (attach / detach). ``replaced`` carries the previous row
 * when ``attach_session`` overwrites an existing (channel, account,
 * peer) binding — letting the TUI tell the user "you just replaced
 * X" instead of treating attach as a silent destructive op.
 */
export interface SessionAliasChangedEnvelope {
  type: 'session_alias_changed';
  data: {
    action: 'attached' | 'detached';
    alias: SessionAliasRow;
    replaced?: SessionAliasRow | null;
  };
}

export interface ChannelAccountsEnvelope {
  type: 'channel_accounts';
  data: Array<{ channel?: string; id?: string; [k: string]: unknown }>;
  /** What each channel signs in with (`ChannelForms`). */
  forms?: unknown;
}

export interface ChannelAccountAddedEnvelope {
  type: 'channel_account_added';
  data: { ok?: boolean; channel?: string; account_id?: string; error?: string };
}

export interface SessionLoadedEnvelope {
  type: 'session_loaded';
  data: {
    id: string;
    active_branch_id?: string | null;
    turns?: TranscriptPage['turns'];
    window?: TranscriptPage['window'];
    harness?: string;
    harness_agent?: string;
    permission_mode?: PermissionMode;
    permission_version?: number;
    waiting_messages?: Pick<WaitingMessages, 'revision' | 'messages'> | null;
    external_permission_preset?: string;
    settings?: {
      tools_override?: string[] | null;
      thinking_effort?: ThinkingEffort | null;
      service_tier?: string | null;
      permission_mode?: PermissionMode | null;
      permission_version?: number;
    };
    [k: string]: unknown;
  };
}

/** What a read of a conversation carries: its turns and where they stand in it. */
export interface TranscriptPage { turns?: WireTurn[]; window?: Window }

/** The answer to a page read of `load_session`. */
export interface SessionHistoryPageEnvelope {
  type: 'session_history_page';
  data: TranscriptPage & { id: string; request_id?: string };
}

export type TranscriptEnvelope =
  | SessionHistoryPageEnvelope
  | { type: 'transcript_update'; data: TranscriptUpdate }
  // Updates of a conversation were lost, or are no longer sent.
  | { type: 'transcript_gap' | 'view_closed'; data: { session_id: string } };

export interface ModelsListEnvelope {
  type: 'models_list';
  data: { provider?: string; current?: string; models?: string[] };
}

export interface ModelSwitchedEnvelope {
  type: 'model_switched';
  data: { provider?: string; model?: string };
}

export interface StatsEnvelope {
  type: 'stats';
  data: {
    agent?: { id?: string; name?: string; model?: string } | null;
    // Counts — every tile in Welcome's 8-grid wants one of these.
    // Welcome falls back to top_*.length when the count is missing,
    // so it's resilient to old servers, but fresh servers send all
    // of these explicitly so 0 renders as '0' instead of '—'.
    agents_count?: number;
    programs_count?: number;
    skills_count?: number;
    conversations_count?: number;
    functions_count?: number;
    applications_count?: number;
    tools_count?: number;
    providers_count?: number;
    channels_count?: number;
    // Top-N preview lists — one entry per Welcome tile.
    top_programs?: Array<{ name?: string; category?: string }>;
    top_functions?: Array<{ name?: string; category?: string }>;
    top_applications?: Array<{ name?: string; category?: string }>;
    top_skills?: Array<{ name?: string; slug?: string }>;
    top_agents?: Array<{ id?: string; name?: string }>;
    top_sessions?: Array<{ id?: string; title?: string }>;
    top_tools?: string[];
    top_providers?: string[];
    top_channels?: Array<{ channel?: string; id?: string }>;
  };
}

export interface ErrorEnvelope {
  type: 'error';
  action?: string;
  error?: string;
  detail?: string;
  request_id?: string;
  client_request_id?: string;
  session_id?: string;
  data?: { message?: string };
}

export interface OperationErrorEnvelope {
  type: 'operation_error';
  data?: {
    action?: unknown;
    code?: unknown;
    request_id?: unknown;
    client_request_id?: unknown;
    session_id?: unknown;
    retryable?: unknown;
    message?: unknown;
  };
}

export interface LegacyActionErrorEnvelope {
  type: 'action_error';
  data?: OperationErrorEnvelope['data'];
}

/**
 * A complete inbound channel turn (user message + assistant reply) just
 * landed for some session. Emitted by the channels worker after it
 * persists the turn so any TUI / web client viewing that session_id can
 * append both messages to its transcript live, no /resume refresh.
 */
export interface ChannelTurnEnvelope {
  type: 'channel_turn';
  data: {
    session_id: string;
    agent_id?: string;
    user: { id?: string; text?: string; peer_display?: string; source?: string };
    assistant: { id?: string; text?: string; source?: string };
  };
}

/**
 * QR-login state-machine envelope. Server pushes these on every
 * phase of a wechat (and future QR-based) login: qr_ready /
 * scanned / confirmed / done / expired / error. The TUI renders
 * the ASCII QR + status text in a non-interactive picker until
 * ``done`` arrives.
 */
export interface QrLoginEnvelope {
  type: 'qr_login';
  data: {
    channel?: string;
    account_id?: string;
    phase: 'qr_ready' | 'scanned' | 'confirmed' | 'done' | 'expired' | 'error';
    url?: string;
    ascii?: string;
    message?: string;
    credentials?: Record<string, unknown>;
    already_configured?: boolean;
  };
}

/**
 * SessionDB FTS5 search results. Sent by the server in response to a
 * ``search_messages`` action; the TUI's /search command consumes these
 * to render a picker of matched messages with their session context.
 */
export interface SearchResultsEnvelope {
  type: 'search_results';
  data: {
    query: string;
    total: number;
    results: Array<{
      session_id: string;
      session_title?: string;
      session_source?: string;
      message_id: string;
      role: string;
      preview: string;
      content?: string;
      timestamp?: number;
    }>;
  };
}

export type PermissionChangedEnvelope = {
  type: 'permission_changed';
  data: {
    session_id: string; branch_id?: string | null; active_branch_id?: string | null;
    mode?: PermissionMode; version?: number; error?: string; request_id?: string;
    /** With an error: the Worker has no such conversation, and one begun now starts in this mode. */
    default_mode?: PermissionMode;
  };
};

type BranchReply = { session_id: string; head_msg_id?: string; ok?: boolean };
type WorktreeReply = { worktree_id?: string; status?: string };

export interface ControlReplies {
  session_rename_result: { session_id: string; title?: string; status: string };
  session_delete_result: { session_id: string; status: 'deleted' | 'failed'; error_code?: string };
  session_moved: { session_id: string; project_id: string; ok: boolean };
  sandbox_changed: {
    session_id: string; branch_id?: string; sandbox?: boolean; sandbox_source?: string;
    sandbox_available?: boolean; sandbox_unavailable_reason?: string;
    sandbox_limits_writing_only?: boolean;
  };
  branches_list: { session_id: string; branches?: unknown[]; active?: string; trunk_head?: string | null; graph?: unknown[] };
  branch_renamed: BranchReply & { name?: string };
  branch_deleted: BranchReply & { deleted?: number; new_head?: string | null };
  branch_checked_out: BranchReply & { active_branch_id?: string };
  projects_list: { session_id?: string | null; projects?: unknown[]; current_project_id?: string | null; status?: string };
  machines: { items?: Array<Record<string, unknown>> };
  worktrees_list: { session_id?: string | null; worktrees?: unknown[] };
  merge_worktree_result: WorktreeReply & { merge_sha?: string };
  discard_worktree_result: WorktreeReply;
  keep_worktree_result: WorktreeReply;
}

type ControlReply = {
  [T in keyof ControlReplies]: {
    type: T;
    data: ControlReplies[T] & { request_id?: string; action?: string; error?: string | null };
  };
}[keyof ControlReplies];

export interface TurnHistoryApplyResult {
  session_id?: string;
  msg_id?: string;
  request_id?: string;
  action?: 'revert_turn' | 'reapply_turn';
  status?: string;
  reverted_paths?: string[];
  reapplied_paths?: string[];
  operation_id?: string | null;
  transaction_id?: string | null;
  conflicts?: string[];
  unavailable?: string[];
  observed?: string[];
  errors?: string[];
}

export type WsEnvelope =
  | { type: 'revert_turn_result'; data: TurnHistoryApplyResult }
  | { type: 'reapply_turn_result'; data: TurnHistoryApplyResult }
  | { type: 'turn_history_state_result'; data: Record<string, unknown> }
  | PermissionChangedEnvelope
  | ChatAckFrame
  | ChatWaitingFrame
  | WaitingMessagesFrame
  | ChatResponseFrame
  | EventEnvelope
  | ExecutionCommandUpdatedFrame
  // The backend paused a function for the user's decision (runtime.ask,
  // confirm, tool approval), or took the request back: answered here,
  // elsewhere, or stopped. Rendered in the input slot as a `question` picker.
  | QuestionAskedFrame
  | QuestionRepliedFrame
  | QuestionRejectedFrame
  | AgentsListEnvelope
  | SessionsListEnvelope
  | SessionLoadedEnvelope
  | TranscriptEnvelope
  | StatsEnvelope
  | ModelsListEnvelope
  | ModelSwitchedEnvelope
  | ChannelBindingsEnvelope
  | SessionAliasesEnvelope
  | SessionAliasChangedEnvelope
  | ChannelAccountsEnvelope
  | ChannelAccountAddedEnvelope
  | ChannelTurnEnvelope
  | QrLoginEnvelope
  | SearchResultsEnvelope
  | ErrorEnvelope
  | OperationErrorEnvelope
  | LegacyActionErrorEnvelope
  | { type: 'jobs_list'; data: { session_id?: string | null; jobs: JobRow[] } }
  | { type: 'job'; data: { job: JobRow | null; error?: string } }
  | {
      type: 'job_status';
      data: {
        job_id: string;
        session_id?: string;
        status: string;
        resource?: JobResourceView;
      };
    }
  | {
      type: 'execution.replay';
      data: {
        execution_id: string;
        snapshot?: Record<string, unknown>;
        events?: Array<Record<string, unknown>>;
        event_cursor?: EventCursor;
        error?: string;
      };
    }
  | { type: 'settings'; data: unknown[] }
  | {
      type: 'setting_result';
      data: { key: string; applied?: string; value?: unknown; note?: string; error?: string };
    }
  | { type: 'attended_changed'; data: { session_id: string; attended: boolean } }
  | { type: 'running_task'; data: RunIdentity & { func_name?: string } }
  | { type: 'running_task_clear'; data: RunIdentity }
  | {
      type: 'run_state';
      data: RunIdentity & {
        request_id?: string;
        run_active: boolean;
        run_task?: Partial<RunIdentity> | null;
        /** A restarted Worker has not decided whether an interrupted turn goes on. */
        restart_undecided?: boolean;
      };
    }
  | { type: 'worker_capabilities'; data?: Record<string, unknown>; server?: ServerIdentity }
  | {
      type: 'execution.updated';
      execution: {
        execution_id: string;
        session_id?: string;
        status?: string;
        reason_code?: string;
        status_version?: number;
      };
    }
  | { type: 'spawn_job_result'; data: Record<string, unknown> }
  | ControlReply
  | { type: 'branch_name_deleted'; data: { session_id: string; head_msg_id?: string } }
  | { type: 'session_updated'; data: { id?: string; session_id?: string; title?: string; [k: string]: unknown } }
  | { type: 'session_deleted'; session_id?: string }
  | { type: 'running_sessions'; data: { sessions?: Array<{ session_id?: string }> } }
  | { type: 'app_activity'; data: { session_id?: string; activity?: unknown } }
  | { type: 'side_question_answer'; data: { session_id?: string; request_id?: string; text?: string; model?: string; error_code?: string; error_reason?: string } }
  // A model of a comparison started, was stopped or asked again, or its reply was taken over.
  | { type: 'comparison_changed'; data: { session_id?: string; id?: string } }
  | { type: 'compare_options' | 'compare_state' | 'compare_stopped' | 'compare_retried' | 'compare_taken'; data: { request_id?: string; ok?: boolean } }
  // The continuation of a reply a usage limit ended was set, cancelled or started.
  | { type: 'limit_continuation'; data: { session_id?: string; reply_id?: string } }
  // Something a panel shows changed (openprogram/host/_platform/changes.py).
  | { type: 'changed'; topic: string; keys?: string[] | null }
  | { type: 'pong' };

export type WsListener = (ev: WsEnvelope) => void;
export type ConnectionState = 'connecting' | 'connected' | 'disconnected';
export type StateListener = (state: ConnectionState) => void;

/** How long an open connection may leave a ping unanswered (the web's wait
 *  on this computer): a busy Worker answers it late. */
const PING_ANSWER_MS = 25_000;

/** How long a connection without a load has to last for the next one to be
 *  made at once again. */
const STEADY_MS = 2_000;

export class BackendClient {
  private ws: WebSocket | null = null;
  private listeners = new Set<WsListener>();
  private stateListeners = new Set<StateListener>();
  private url: string;
  private retry = 0;
  // The current connection: when it opened, and whether the conversation it
  // was asked for has come. One that is closed over that load opens like any
  // other, so opening alone does not shorten the next wait.
  private openedAt = 0;
  private load: 'none' | 'awaited' | 'answered' = 'none';
  private state: ConnectionState = 'connecting';
  private queue: Exclude<WsRequest, ChatCommand>[] = [];
  private hasConnected = false;
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  private closed = false;
  private executionCursors = new Map<string, number>();
  // What the Worker on the current socket announced (`worker_capabilities`).
  private capabilities = new Set<string>();
  // When the current connection was last heard, and last asked to answer.
  private heardAt = 0;
  private pingedAt = 0;
  /** The language this connection's Worker answers in: the one of the handshake, or named by a later command. */
  private told = language();

  constructor(url: string) {
    this.url = url;
  }

  private setState(next: ConnectionState): void {
    if (this.state === next) return;
    this.state = next;
    for (const l of this.stateListeners) l(next);
  }

  getState(): ConnectionState {
    return this.state;
  }

  connect(): void {
    // A manual replacement has the same delivery boundary as a wire close.
    if (this.ws || this.reconnectTimer) this.close();
    this.closed = false;
    this.setState('connecting');
    // The owner token rides in the Authorization header, never in the URL
    // query, and only when the URL is our own backend.
    const socket = new WebSocket(
      this.url,
      isBackendUrl(this.url) ? { headers: backendAuthHeaders() } : undefined,
    );
    this.ws = socket;
    this.told = language();
    const fragments = createHistoryFragmentDecoder();
    const heard = () => { this.heardAt = Date.now(); };
    socket.on('ping', heard);
    socket.on('pong', heard);
    socket.on('open', () => {
      if (this.closed || this.ws !== socket) return;
      heard();
      this.pingedAt = 0;
      this.load = 'none';
      // A new socket may reach another Worker; it announces itself again.
      this.capabilities.clear();
      this.setState('connected');
      this.hasConnected = true;
      this.openedAt = Date.now();
      const q = this.queue.splice(0);
      for (const a of q) this.send(a);
      for (const [execution_id, after_sequence] of this.executionCursors) {
        this.send({ action: 'execution.replay', execution_id, after_sequence });
      }
    });
    socket.on('message', (raw) => {
      if (this.closed || this.ws !== socket) return;
      heard();
      try {
        const wire = String(raw);
        const parsed = JSON.parse(wire);
        for (const whole of fragments.receive(wire, parsed)) this.receive(whole === wire ? parsed : JSON.parse(whole));
      } catch {
        // ignore
      }
    });
    socket.on('close', () => {
      if (this.closed || this.ws !== socket) return;
      this.ws = null;
      const steady = this.load === 'none' && this.openedAt > 0 && Date.now() - this.openedAt >= STEADY_MS;
      if (this.load === 'answered' || steady) this.retry = 0;
      this.openedAt = 0;
      this.load = 'none';
      this.setState('disconnected');
      if (this.closed || this.ws) return;
      const baseDelay = this.hasConnected ? 200 : 50;
      const delay = Math.min(5000, baseDelay * Math.pow(2, this.retry++));
      const timer = setTimeout(async () => {
        if (isBackendUrl(this.url)) await renewBackendToken();
        // Closed or connected by hand meanwhile.
        if (this.reconnectTimer !== timer) return;
        this.reconnectTimer = null;
        this.connect();
      }, delay);
      this.reconnectTimer = timer;
    });
    socket.on('error', () => {
      // close handler will reconnect
    });
  }

  private receive(parsed: any): void {
    if (!parsed || typeof parsed !== 'object' || typeof parsed.type !== 'string') return;
    this.trackExecutionCursor(parsed as Record<string, unknown>);
    if (parsed.type === 'worker_capabilities') this.noteCapabilities(parsed);
    if (parsed.type === 'session_loaded' || (parsed.data ?? parsed).action === 'load_session') this.load = 'answered';
    for (const l of this.listeners) l(parsed as WsEnvelope);
  }

  /** A command as it is sent. One that follows a change of the interface's language names it for this connection. */
  private frame(req: WsRequest): string {
    const now = language();
    // An execution command takes no other fields; the next command tells it.
    if (now === this.told || String((req as { action?: unknown }).action ?? '').startsWith('execution.')) return JSON.stringify(req);
    this.told = now;
    return JSON.stringify({ ...req, language: now });
  }

  /** Chat admission and session controls never enter the transport reconnect queue. */
  sendNow(req: WsRequest): boolean {
    if (this.state !== 'connected' || !this.ws || this.ws.readyState !== WebSocket.OPEN) return false;
    try {
      this.ws.send(this.frame(req));
      return true;
    } catch {
      return false;
    }
  }

  /**
   * Called again and again while an answer is awaited: ping the connection,
   * and replace it once a ping stays unanswered. A computer that slept or
   * changed its network can leave a connection open on which nothing arrives.
   * The Worker's WebSocket layer answers the ping, also while a command of
   * this connection is still handled. Returns whether the connection was
   * heard lately: right after a sleep nobody can tell yet.
   */
  checkConnection(): boolean {
    if (this.state !== 'connected' || this.ws?.readyState !== WebSocket.OPEN) return false;
    const heard = Date.now() - this.heardAt < PING_ANSWER_MS;
    if (this.heardAt >= this.pingedAt) {
      this.pingedAt = Date.now();
      this.ws.ping();
    } else if (Date.now() - this.pingedAt >= PING_ANSWER_MS) {
      this.ws.terminate();
    }
    return heard;
  }

  send(req: Exclude<WsRequest, ChatCommand>): void {
    if (this.state !== 'connected' || !this.ws || this.ws.readyState !== WebSocket.OPEN) {
      this.queue.push(req);
      return;
    }
    if (req.action === 'load_session') this.load = 'awaited';
    this.ws.send(this.frame(req));
  }

  private trackExecutionCursor(frame: Record<string, unknown>): void {
    const data = (frame.data && typeof frame.data === 'object' ? frame.data : frame) as Partial<CommandUpdate>;
    const cursor: Partial<EventCursor> | undefined = data.event_cursor;
    if (!cursor || typeof cursor !== 'object') return;
    if (typeof cursor.execution_id !== 'string' || !Number.isSafeInteger(cursor.next_sequence)) return;
    const next = Number(cursor.next_sequence);
    const previous = this.executionCursors.get(cursor.execution_id);
    this.executionCursors.set(cursor.execution_id, next - 1);
    if (previous !== undefined && next > previous + 2) {
      this.send({ action: 'execution.replay', execution_id: cursor.execution_id, after_sequence: previous });
    }
  }

  /** `data` has the control capabilities as flags; `server.capabilities`
   *  lists every capability, those added later among them. */
  private noteCapabilities(frame: { data?: unknown; server?: Partial<ServerIdentity> }): void {
    this.capabilities.clear();
    for (const [name, on] of Object.entries((frame.data ?? {}) as Record<string, unknown>)) {
      if (on === true) this.capabilities.add(name);
    }
    const listed = frame.server?.capabilities;
    if (!Array.isArray(listed)) return;
    for (const name of listed) if (typeof name === 'string') this.capabilities.add(name);
  }

  /** Whether the Worker on the current socket announced `name`. */
  hasCapability(name: string): boolean {
    return this.capabilities.has(name);
  }

  on(listener: WsListener): () => void {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  }

  onState(listener: StateListener): () => void {
    this.stateListeners.add(listener);
    listener(this.state);
    return () => this.stateListeners.delete(listener);
  }

  close(): void {
    this.closed = true;
    if (this.reconnectTimer) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    this.ws?.removeAllListeners('close');
    this.ws?.close();
    this.ws = null;
    this.setState('disconnected');
  }
}
