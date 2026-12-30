// Domain types for the session store. Split out of session-store.ts
// (was a 900-line god-file mixing ~300 lines of type defs with the
// Zustand store). Re-exported from ./index so `@/lib/session-store`
// import paths are unchanged.

export type {
  AssistantBlock, ChatMsg, Citation, CredentialNotice, MessageStatus, NoticeItem, RetryStatus,
  TreeNode, TurnFileSummary, TurnFileSummaryFile,
} from "../chat/transcript/model/rows";
export type {
  ToolPreparingEntry, ToolPreparingEvent, ToolPreparingPhase,
} from "../chat/tool-preparing";

export interface FnParam {
  name: string;
  /** Friendly label shown in the function form. Falls back to `name`
   *  when omitted; backend `Agent.method_options input metadata` can set
   *  `label: "..."` to rename cryptic param names (e.g. `fn` → "function"). */
  label?: string;
  type?: string;
  required?: boolean;
  description?: string;
  default?: string;
  placeholder?: string;
  hidden?: boolean;
  /** Legacy execution-setting marker: accepted by explicit programmatic calls,
   *  excluded from all user function forms. It must not create a settings UI. */
  advanced?: boolean;
  multiline?: boolean;
  options?: string[];
  options_from?: string;
}

export interface AgenticFunction {
  continuation?: { supported: boolean; reason?: string; boundary?: string; state?: string };
  name: string;
  description?: string;
  category?: string;
  params_detail?: FnParam[];
}

/** A "system needs a decision" request surfaced in the composer — the
 *  `data` payload of a question.asked frame (runtime.ask / confirm /
 *  tool approval). See composer modes (docs/reference/design/ui/composer/composer-interaction-modes.html). */
export interface PendingDecision {
  id: string;
  /** Owning conversation; output cards never target the active composer. */
  sessionId: string;
  /** Exact canonical wait target.  A question card never infers these from a session. */
  executionId: string;
  /** The reply this decision was asked in, when it was asked while this
   *  window watched the run: its settled card stays under that reply. */
  anchorId?: string;
  waitGeneration: number;
  expectedVersion: number;
  kind: "ask" | "confirm" | "approval" | "form" | "ask_many" | "secure_input";
  prompt: string;
  /** approval-only: `prompt`, `reason` and `options` in Chinese; `inReadersLanguage` picks. */
  promptZh?: string;
  reasonZh?: string;
  optionsZh?: string[];
  options: string[];
  multi: boolean;
  allow_custom: boolean;
  detail?: string;
  /** approval-only: the tool being gated + its args, for the danger summary. */
  tool?: string;
  args?: Record<string, unknown>;
  /** approval-only: danger level for card highlighting. */
  risk_level?: "low" | "medium" | "high";
  allowedScopes?: string[];
  /** approval-only: exact permission rules saved if allowed for conversation or always. */
  keptRules?: string[];
  /** The sub-agent that asks, when it is not the conversation's own agent. */
  askedBy?: string;
  /** approval-only: why it is asked, and what allowing it for longer covers. */
  reason?: string;
  /** form-only: flat-object field schema (field name → {type, title,
   *  description, enum, default, …}). The answer is an object (field → value).
   *  See runtime.form / docs/design/runtime/user-input-requests.md Phase 4a. */
  schema?: Record<string, FormFieldSchema>;
  /** ask_many-only: a group navigated one question at a time and submitted together.
   *  The answer is an ordered list (one
   *  per question). See runtime.ask_many. */
  questions?: AskOne[];
  /** secure_input-only: the page or command that asks, and the fields. What is
   *  typed goes to `POST /api/execution/wait/secure-input`, never into an answer. */
  secureForm?: import("../net/ws/wire.generated").SecureForm;
  /** When the request closes by itself, in seconds since 1970. */
  expiresAt?: number;
}

/** One question inside an ask_many group. */
export interface AskOne {
  prompt: string;
  /** Presentation metadata; option strings remain the canonical answer values. */
  question_title?: string;
  option_descriptions?: Record<string, string>;
  options: string[];
  multi: boolean;
  allow_custom: boolean;
}

/** Per-session composer settings — web search / sandbox toggles + thinking effort.
 *  Persisted per session (see composerSettingsBySession) so each chat
 *  keeps its own; "" thinking means "model default". */
export interface ComposerSettings {
  /** Stable identity of the branch whose settings are currently loaded. */
  active_branch_id?: string | null;
  /** A checkout selected a branch whose controls have not loaded yet. */
  branchSettingsPending?: boolean;
  /** One explicit checkout, even when it selects the branch already shown. */
  pendingCheckout?: { id: string; sameBranch: boolean; previousVersion?: number };
  /** First-turn Agent intent, scoped and persisted with this composer draft. */
  agentInvocation?: import("@/lib/agents/start-conversation").AgentConversationIntent;
  thinking: string;
  webSearch: boolean;
  fast: boolean;
  fastByModel?: Record<string, boolean>;
  /** Permission mode for this session's tool calls: ask/acceptEdits/
   *  plan/auto/bypass. "" means inherit (backend resolves session →
   *  project → ask). */
  permission_mode: string;
  /** Last effective mode echoed by the backend (chat_ack / session_loaded). */
  effective_permission?: string;
  permission_version?: number;
  /** Unattended: nobody watching → the agent's user-question tool is
   *  withheld so it never blocks on a prompt no one can answer. Web default
   *  is attended (false); toggled from the composer "+" menu, mirrored to
   *  the backend via the set_attended WS action. */
  unattended: boolean;
  /** Session Sandbox override. true/false is explicit; omitted inherits
   *  the project/global default (system default is on). */
  sandbox?: boolean;
  /** The knowledge collections chosen for the branch, by id; empty is none, null or left out follows its
   *  project and Agent. */
  knowledge?: string[] | null;
  /** Controls the person changed in a draft (``thinking``, ``webSearch``):
   *  its first message carries only these; the rest follow the Agent. */
  draftTouched?: string[];
  /** The loaded branch's settings as the server resolves them: each
   *  value, its source (``branch``, ``agent``, ``project``, ``global``) and
   *  what it is when the branch sets nothing (``inherited``). */
  resolved?: ResolvedBranchSettings;
}

/** ``resolved`` of a branch-settings read (``branch_settings.resolved_settings``). */
export interface ResolvedBranchSettings {
  values?: Record<string, unknown>;
  sources?: Record<string, string>;
  inherited?: Record<string, unknown>;
}

/** One field in a runtime.form schema (MCP-elicitation flat object). */
export interface FormFieldSchema {
  type?: "string" | "integer" | "number" | "boolean";
  title?: string;
  description?: string;
  enum?: string[];
  default?: string | number | boolean;
  minimum?: number;
  maximum?: number;
}

export interface ConvSummary {
  id: string;
  title: string;
  created_at?: number;
  /** Last-activity timestamp — the sidebar's recency-sort key. */
  updated_at?: number;
  /** Sidebar placement (see sessions-list helpers' LegacyConv). */
  sort_at?: number;
  sort_since?: number;
  agent_id?: string;
  source?: string;
  /** The outside agent it was brought in from (`codex`), synced or imported by hand. */
  origin?: string | null;
  peer_display?: string;
  channel?: string;
  /** Remote machine identifier hosting this conversation; omitted for local chats. */
  machine_id?: string;
  /** The outside agent it runs in now (`codex`) and that agent's model. */
  harness?: string;
  model?: string;
  account_id?: string;
  peer?: string;
  preview?: string | null;
  pinned?: boolean;
  archived?: boolean;
  group?: string;
  /** Sidebar lifecycle status (`needs_input`, `done`, `failed`, `running`, `idle`). */
  status?: "needs_input" | "done" | "failed" | "running" | "idle" | (string & {});
  unread?: boolean;
  project?: string;
  /** The project it is in, by the id `list_projects` gives it; none, or one
   *  that is not there, is the home project (`projectFinder`). */
  project_id?: string;
  /** Shown by its tab alone, never by a list (lib/chat/private-chats.ts). */
  private?: boolean;
  /** A conversation of an earlier version that could not be brought into the present form: why. */
  not_converted?: string;
  workspace_alignment?: {
    status?: "aligned" | "mismatch";
    reason?: string;
    source_head_id?: string | null;
    target_head_id?: string | null;
    decision?: string | null;
  };
}

/** The server's counts of the whole list (`list_counts`). */
export interface ConversationCounts {
  active: number;
  archived: number;
  /** The active ones of each project, by its id; every project is there. */
  projects: Record<string, number>;
}

export interface RunningTask {
  session_id: string;
  branch_id?: string;
  msg_id: string;
  /** The reply row the server writes for this turn, as the server names it. */
  reply_id?: string;
  func_name?: string;
  started_at?: number;
  execution_id?: string;
  status_version?: number;
  cancelling?: boolean;
  /** What the branch's foreground operation is: a reply, `compact`, a
   *  `rewind`, a `retry` or `edit`, a `function` run. */
  op_kind?: string;
  /** The operation's id; Stop names it for an operation with no execution. */
  op_id?: string;
  /** The id the page gave the request that started this run (a function
   *  run, a retry); Stop names the run by it before the server's answer
   *  names its execution. */
  client_request_id?: string;
  /** A step the running turn is in that the run indicator names
   *  (`compact` while the turn compacts its context). */
  phase?: string;
}

/**
 * Normalized shape.
 *
 * ``rowsByView[viewKey]`` holds one view's rows, keyed by id.
 * ``messageOrder[viewKey]`` holds that view's ordered id list. Split this
 * way so a streaming delta only touches one row and leaves
 * ``messageOrder`` untouched —
 * components that subscribe to the id list (e.g. the scroll container)
 * don't re-render per token, only bubbles subscribed to *their own*
 * id do. Matches the pattern Claude.ai / ChatGPT webapps use.
 *
 * Cross-conversation cleanup: removing a conversation drops its views
 * from both maps.
 */
/** One side of a conversation's model settings: the fields its chips read. */
export interface AgentBadgeInfo {
  provider?: string;
  model?: string;
  session_id?: string;
  locked?: boolean;
  /** 当前模型有无 Fast（service_tier）档；false/缺省 → composer 隐藏
   *  "高速"开关（与 thinking_levels 为空隐藏思考菜单同一模式）。 */
  fast?: boolean;
  fast_capability?: { status: string; source: string };
  /** The model's effort levels and default, as GET /api/agent_settings sends them. */
  thinking?: { options?: { value: string; desc?: string }[]; default?: string };
  /** The engine the branch runs in (`null`: OpenProgram's own; `"codex"`)
   *  and that harness's agent choice (lib/models/harnesses.ts). */
  harness?: string | null;
  harness_agent?: string | null;
  /** Whether an Antigravity chat is already linked to a running Antigravity App conversation. */
  antigravity_app_thread?: boolean;
}
export interface AgentSettingsState {
  chat?: AgentBadgeInfo;
  exec?: AgentBadgeInfo;
}

