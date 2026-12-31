import type { BackendClient, PermissionMode } from '../../ws/client.js';
import { tr } from '../../i18n.js';

export interface REPLProps {
  client: BackendClient;
  initialAgent?: string;
  initialConversation?: string;
  /** Use the cursor-addressed alternate terminal buffer (default). */
  altScreen?: boolean;
  /** Flatten terminal chrome for assistive technology; implies inline mode. */
  screenReader?: boolean;
  /** The first conversation is a private chat. */
  startsPrivate?: boolean;
}

export interface AgentInfo {
  id: string;
  name: string;
  model?: string | { provider?: string; id?: string };
  thinking_effort?: ThinkingEffort;
  default?: boolean;
}

export interface HarnessRow {
  id: string;
  label?: string;
  installed?: boolean;
  version?: string;
  signedIn?: boolean;
  /** An ACP agent: what it said of its sign-in, and the command that signs in. */
  signIn?: { state?: string; command?: string; then?: string };
  models?: { id: string; label?: string }[];
  /** An added agent's environment variables whose value is not on that computer. */
  missingEnv?: string[];
  /** Why the agent's server did not start the last time. */
  checkError?: string | null;
  /** `this_computer_only` or `unreachable` for a conversation on another machine; `detail` says why. */
  error?: string;
  detail?: string;
  /** What to run to install it or sign in; `machine` and `connect` are empty for this computer. */
  setup?: { machine: string; connect: string; install?: string; url?: string; signIn?: string; then?: string };
  permissionPreset?: string;
}

export interface ProjectRow {
  id: string;
  name: string;
  path?: string;
  is_default?: boolean;
  hidden?: boolean;
  session_count?: number;
}

export const ALL_THINKING_EFFORTS = [
  'off',
  'minimal',
  'low',
  'medium',
  'high',
  'xhigh',
  'max',
  'ultra',
  'persistent',
] as const;

export type ThinkingEffort = (typeof ALL_THINKING_EFFORTS)[number];

export const isThinkingEffort = (value: unknown): value is ThinkingEffort =>
  typeof value === 'string' && (ALL_THINKING_EFFORTS as readonly string[]).includes(value);

export interface FastCapability {
  status: 'supported' | 'unsupported' | 'unknown' | string;
  source?: string;
}

export type { PermissionMode };

/** The tiers in the picker's order. */
export const PERMISSION_MODES: PermissionMode[] =
  ['bypass', 'auto', 'ask', 'plan'];

/** The product's default, shown until the Worker names the mode that applies. */
export const DEFAULT_PERMISSION_MODE: PermissionMode = 'bypass';

export const PERMISSION_LABELS: Record<PermissionMode, string> = {
  get bypass() { return tr('Bypass permissions', '跳过权限确认'); },
  get auto() { return tr('Auto', '自动'); },
  get ask() { return tr('Manual', '手动'); },
  get plan() { return tr('Plan', '计划'); },
  get acceptEdits() { return tr('Accept edits', '接受编辑'); },
};

export interface Activity {
  /** Verb shown next to the spinner — "Thinking", "Calling Bash", etc. */
  verb: string;
  /** Optional inline detail — usually the truncated tool input. */
  detail?: string;
  /** Wall clock when this turn started (used for elapsed display). */
  startedAt: number;
  /** Cumulative characters received from text deltas. */
  streamedChars?: number;
  /** Wall clock when streaming first started (text first delta). */
  streamStartedAt?: number;
}

/**
 * Discriminator for the legacy picker switch in REPL — whichever value
 * is set, the corresponding branch in PickerRouter renders. ``null``
 * means no picker is open and PromptInput owns the bottom row.
 *
 * The list grew alongside channel-binding work:
 *   - channel_action: after picking channel+account, choose binding
 *     mode (catch-all this conv / per-peer / list).
 *   - channel_peer_input: prompt for peer_id (e.g. wxid_xxx).
 *   - channel_qr_wait: show ASCII QR + status while wechat login is
 *     in progress.
 *   - channel_overwrite_confirm: a previous alias would be replaced
 *     — make the user explicitly opt in instead of silently overwriting.
 */
export type PickerKind =
  | null
  | 'model' | 'resume' | 'agent' | 'harness' | 'project' | 'channel' | 'channel_account' | 'theme' | 'language' | 'effort'
  // Permission tier picker, numbered like the web menu.
  | 'permission'
  | 'branch'
  | 'jobs' | 'job_detail'
  | 'settings'
  | 'commands' | 'shortcuts' | 'shortcut_record'
  | 'context_search' | 'context_search_results'
  | 'register_account_id' | 'register_token'
  | 'channel_action' | 'channel_peer_input' | 'channel_qr_wait'
  | 'channel_overwrite_confirm'
  | 'acct_list' | 'acct_action' | 'acct_rename' | 'acct_add_code'
  | 'acct_login_name' | 'acct_login_method' | 'acct_login'
  // runtime.ask / confirm / approval occupies the input slot — same role
  // as the web composer's question/approval mode. Driven by
  // useOpenQuestions, not by a user slash command.
  | 'question';

/**
 * A "system needs a decision" request surfaced in the input slot — the
 * `data` payload of a question.asked frame (runtime.ask / confirm / tool
 * approval). Identical to the web composer's PendingDecision
 * (apps/web/lib/session-store.ts) so both surfaces share one backend
 * contract. A FIFO queue holds these; the head occupies the input slot
 * as the `question` picker. See
 * docs/reference/design/ui/composer/composer-interaction-modes.html.
 */
export interface PendingDecision {
  id: string;
  executionId: string;
  waitGeneration: number;
  expectedVersion: number;
  kind: 'ask' | 'confirm' | 'approval' | 'form' | 'ask_many' | 'secure_input';
  prompt: string;
  options: string[];
  multi: boolean;
  allow_custom: boolean;
  detail?: string;
  /** approval-only: the gated tool + its args, for the danger summary. */
  tool?: string;
  args?: Record<string, unknown>;
  /** approval-only: how far an answer may allow (`once`, `session`, `always`).
   *  The Worker refuses any other. */
  scopes?: string[];
  /** approval-only: why it is asked, and what allowing it for longer covers. */
  reason?: string;
  /** The sub-agent that asks, when it is not the conversation's own agent. */
  askedBy?: string;
  /** form-only: flat-object field schema (field name → field def). The
   *  answer is an object (field → value). runtime.form / Phase 4a. */
  schema?: Record<string, FormFieldSchema>;
  /** ask_many-only: a packed group of questions answered one screen with
   *  prev/next switching, submitted together as a list. runtime.ask_many. */
  questions?: AskOne[];
  /** secure_input-only: the page or command that asks, and the fields. */
  secureForm?: import('../../ws/wire.generated.js').SecureForm;
}

/** One question inside an ask_many group. */
export interface AskOne {
  prompt: string;
  options: string[];
  multi: boolean;
  allow_custom: boolean;
}

/** One field in a runtime.form schema (MCP-elicitation flat object). */
export interface FormFieldSchema {
  type?: 'string' | 'integer' | 'number' | 'boolean';
  title?: string;
  description?: string;
  enum?: string[];
  default?: string | number | boolean;
  minimum?: number;
  maximum?: number;
}

/** One branch as returned by ws `list_branches`. */
export interface BranchRow {
  head_msg_id: string;
  name: string;
  is_named?: boolean;
  active?: boolean;
  created_at?: number;
}

/** Pending attach payload paused in front of an overwrite confirm. */
export interface PendingAttach {
  channel: string;
  account_id: string;
  peer_kind: 'direct' | 'group' | 'channel';
  peer_id: string;
  session_id: string;
  existingSessionId: string;
  /**
   * Done-message lines pushSystem'd after attach lands. Captured at
   * confirm-time so the surface text matches whatever flow opened
   * the confirm (catch-all / peer / etc.).
   */
  successMessage: string;
}

/** Cached row from session_aliases.json — server returns these verbatim. */
export interface SessionAliasRow {
  channel?: string;
  account_id?: string;
  peer?: { kind?: string; id?: string };
  agent_id?: string;
  session_id?: string;
}

/** Channel-account row — `list_channel_accounts` envelope payload. */
export interface ChannelAccountRow {
  channel?: string;
  account_id?: string;
  configured?: boolean;
}

/** The chat channels, in the order the pickers list them. */
export const CHANNELS = ['wechat', 'telegram', 'discord', 'slack', 'feishu', 'dingtalk'];

/** What each channel signs in with, sent beside the accounts; WeChat has a QR code instead. */
export type ChannelForms = Record<string, {
  fields: Array<{ key: string; label: [string, string]; hint: [string, string]; secret: boolean }>;
  note?: [string, string];
}>;

/** Past conversation row — `conversations_list` envelope payload. */
export interface PastConversation {
  id?: string;
  title?: string;
  created_at?: number;
  /** Channel name for channel-bound sessions ("wechat", "telegram", …). */
  source?: string;
  /** Display name for the bound peer (e.g. WeChat nickname). */
  peer_display?: string;
  channel?: string | null;
  updated_at?: number;
  project?: string;
  /** The computer it is on; none for this one. */
  machine_id?: string;
  status?: string;
  unread?: boolean;
  archived?: boolean;
  /** What it is doing in its own app (the Claude app, Codex). */
  app_activity?: unknown;
}

export interface SearchResultRow {
  session_id: string;
  session_title?: string;
  session_source?: string;
  message_id: string;
  role: string;
  preview: string;
  content?: string;
  timestamp?: number;
}

/** Two-step token register form (channel + account_id, then token). */
export interface RegisterForm {
  channel?: string;
  accountId?: string;
  /** The values entered so far, by field. */
  credentials?: Record<string, string>;
}

/**
 * Live activity for a conv the TUI is NOT currently focused on — used
 * to surface inbound channel turns (wechat / telegram / ...) without
 * polluting the main transcript. Each entry tracks the latest user
 * message + the assistant reply as it streams, so the bottom feed can
 * show e.g. `wechat:bot42 → main: streaming…` in real time.
 */
export interface ChannelActivity {
  convId: string;
  /** Channel platform ("wechat", "telegram", ...) when known. */
  source?: string;
  /** Display name for the bound peer (e.g. WeChat nickname). */
  peerDisplay?: string;
  /** Last user message text seen on this conv. */
  userText?: string;
  /** Buffered assistant text deltas — grows as `text_delta` events arrive. */
  streamingText: string;
  /** Final assistant text once the turn ends (`result` event). */
  finalText?: string;
  /** True between the first stream_event and the result event. */
  streaming: boolean;
  /** Last update wall-clock — used to age out idle entries. */
  lastUpdate: number;
}
