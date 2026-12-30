import { execFile } from 'child_process';
import { homedir } from 'node:os';
import { resolve } from 'node:path';
import { BackendClient } from '../ws/client.js';
import type { ForkPayload, RetryPayload, SteerPayload } from '../ws/wire.generated.js';
import type { FastCapability, PermissionMode, PickerKind, ThinkingEffort } from '../screens/repl/types.js';
import { ALL_THINKING_EFFORTS } from '../screens/repl/types.js';
import { allSlashCommands } from './registry.js';
import { padCells } from '../theme/paint.js';
import { stringWidth } from '../runtime/ink/stringWidth.js';
import { askWorker } from './controlRequests.js';
import { cancelSignIn, connectServer, serverLine, serverText, signInAgain, type McpServer } from './mcpConnect.js';
import { backendBase, backendFetch, openInBrowser, webUiUrls } from '../utils/backend.js';
import { countText } from '../../../web/lib/i18n/format.ts';
import { LANGUAGES, tr, type LanguageSetting } from '../i18n.js';
import { chooseLanguage } from '../utils/languageSetting.js';

/** An execution command typed as a slash command, with its payload. */
type ExecutionRequest =
  | ['steer', SteerPayload]
  | ['fork', ForkPayload]
  | ['retry', RetryPayload];

export interface SlashContext {
  client: BackendClient;
  /** Append a system-style note (gray, no role label). */
  pushSystem: (text: string) => void;
  clearCommitted: () => void;
  newSession: () => void;
  exit: () => void;
  /** Open an interactive picker. The kind union lives in
   *  screens/repl/types.ts — a second inline copy here drifted behind
   *  it once already (missing 'branch'). */
  openPicker: (kind: Exclude<PickerKind, null>) => void;
  /** Open the in-TUI Claude-account panel (claude-code provider): add /
   *  activate / deactivate / rename / remove, all without leaving the TUI. */
  openClaudeAccounts: () => void;
  /** Open the in-TUI account panel for ANY provider (same ops, generic over
   *  provider id) — the unified manager behind `/login <provider>`. */
  openProviderAccounts: (providerId: string) => void;
  /** Apply a theme by name. Returns true on success, false on unknown name. */
  setTheme?: (name: string) => boolean;
  /** Toggle (or set) the "tools-on" flag passed with the next chat turn. */
  /** Current thinking budget shown on the bottom bar and sent with chat turns. */
  currentThinkingEffort?: ThinkingEffort;
  /** Thinking levels advertised by the active model (undefined = fallback to all levels). */
  availableThinkingEfforts?: readonly ThinkingEffort[];
  /** Set the thinking budget for subsequent chat turns. */
  setThinkingEffort?: (effort: ThinkingEffort) => void;
  /** Whether fast mode (service_tier="priority") is currently active. */
  fastMode?: boolean;
  /** Route-aware fast capability from openprogram/models/providers/settings/fast.py. */
  fastCapability?: FastCapability;
  /** Whether the active model/route supports fast mode (undefined = unknown/unloaded). */
  fastSupported?: boolean;
  /** Enable or disable fast mode (wired to session service_tier). */
  setFastMode?: (enabled: boolean) => void;
  /** Current permission tier shown on the bottom bar and sent with chat turns. */
  currentPermissionMode?: PermissionMode;
  /** `/model TEXT`: Auto, provider/model, or the id or name of an enabled model. */
  switchModel: (text: string) => void;
  /** Set the permission tier. */
  setPermissionMode?: (mode: PermissionMode) => void;
  /** Toggle the terminal-bell-on-long-turn-complete flag. */
  toggleBell: () => boolean;
  /** Re-show the Welcome banner as a system note. */
  showWelcome: () => void;
  /** Print details for the current agent. */
  showAgentInfo: () => void;
  /** Export the whole transcript to a markdown file. */
  exportTranscript: (filename?: string) => Promise<string>;
  /** Get the most recent assistant reply text (for /copy). */
  lastAssistantText?: () => string | null;
  /** Copy the given text to the system clipboard. */
  copyToClipboard?: (text: string) => Promise<boolean>;
  currentAgent?: string;
  currentModel?: string;
  currentConversation?: string;
  currentBranchId?: string | null;
  /** Optional explicit working directory (e.g. active worktree) for /diff. */
  activeWorkingDir?: string;
  /** Switch the TUI to another conversation (used by /fork). */
  openConversation?: (sessionId: string, notice?: string) => void;
  submitExecutionCommand?: (...command: ExecutionRequest) => boolean;
  /**
   * Tell the REPL that the *next* ``session_aliases`` envelope should
   * be printed to the system area. Used by /aliases — picker
   * pre-fetches stay silent, so opening /channel doesn't dump a long
   * alias list into the transcript.
   */
  requestAliasesPrint?: () => void;
  /** Submit a generated user turn (used by /review). */
  submitChat?: (text: string) => void;
}

const helpText = (): string => {
  const lines = [tr('Available commands:', '可用命令：')];
  for (const c of allSlashCommands()) {
    const tag = c.source ? ` [${c.source}]` : '';
    lines.push(`  /${padCells(c.name, 14)} ${c.description}${tag}`);
  }
  return lines.join('\n');
};

const attachUsage = () => (
  tr('Usage: /attach <channel> <account> <peer>\n', '用法：/attach <channel> <account> <peer>\n') +
  tr('  channel : wechat | telegram | discord | slack\n', '  channel : wechat | telegram | discord | slack\n') +
  tr('  account : the account_id you registered (e.g. "default", "work")\n', '  account : 注册的 account_id（例如 "default"、"work"）\n') +
  tr('  peer    : the channel-side user/chat id (wxid_xxx, chat_id, …)\n', '  peer    : 渠道侧的用户或聊天 ID（wxid_xxx、chat_id 等）\n') +
  '\n' +
  tr('After attach, that peer\'s inbound messages route into the current\n', '绑定后，该对象的消息会进入当前对话，') +
  tr('session instead of the agent.session_scope default.', '而不是按 agent.session_scope 的默认方式分配。')
);

const detachUsage = () => (
  tr('Usage: /detach <channel> <account> <peer>', '用法：/detach <channel> <account> <peer>')
);

/** Small shell-like tokenizer: quotes group arguments while Windows path
 * backslashes remain literal. It intentionally does not execute or expand. */
const tokenize = (s: string): string[] => {
  const tokens: string[] = [];
  let token = '';
  let quote = '';
  for (let i = 0; i < s.length; i++) {
    const char = s[i]!;
    if (quote) {
      if (char === quote) {
        quote = '';
      } else if (char === '\\' && s[i + 1] === quote) {
        token += quote;
        i++;
      } else {
        token += char;
      }
    } else if (char === '"' || char === "'") {
      quote = char;
    } else if (/\s/.test(char)) {
      if (token) {
        tokens.push(token);
        token = '';
      }
    } else {
      token += char;
    }
  }
  if (token) tokens.push(token);
  return tokens;
};

const expandHome = (path: string): string => path.replace(/^~(?=$|[\\/])/, homedir());

/** The project an MCP server is limited to, by id, name or folder; `all` for none. */
async function projectNamed(client: BackendClient, wanted: string): Promise<{ ids: string[] } | { error: string }> {
  if (wanted.toLowerCase() === 'all') return { ids: [] };
  const reply = await askWorker<{ projects?: Array<{ id: string; name?: string; path?: string | null }> }>(
    client, { action: 'list_projects' }, 'projects_list', 20_000,
  );
  if (!reply.ok) return { error: reply.reason };
  const projects = reply.data.projects ?? [];
  const folder = resolve(expandHome(wanted));
  const same = (a: string, b: string) => (process.platform === 'win32' ? a.toLowerCase() === b.toLowerCase() : a === b);
  for (const found of [
    projects.filter((project) => project.id === wanted),
    projects.filter((project) => project.path && same(resolve(project.path), folder)),
    projects.filter((project) => project.name === wanted),
  ]) if (found.length === 1) return { ids: [found[0]!.id] };
  return { error: tr(`'${wanted}' is no project here. /project lists them.`, `这里没有名为“${wanted}”的项目。/project 可列出项目。`) };
}

const requestError = (error: unknown): string =>
  error instanceof Error ? error.message : String(error);

/** One row of the schema-driven settings list from /api/settings. */
type SettingRow = {
  key: string;
  value?: unknown;
  choices?: string[];
};

/**
 * Try to handle a slash line in-process. Returns true when the command was
 * recognized (caller should NOT forward it to the LLM); false to forward as
 * a plain chat message.
 */
const ALIASES: Record<string, string> = {
  q: 'quit',
  h: 'help',
  n: 'new',
  m: 'model',
  r: 'resume',
  e: 'export',
  s: 'session',
  t: 'tools',
  c: 'clear',
  w: 'welcome',
  perm: 'permissions',
  permission: 'permissions',
};

export const THINKING_EFFORTS: ThinkingEffort[] = [...ALL_THINKING_EFFORTS];

const normalizeThinkingEffort = (raw: string): ThinkingEffort | null => {
  const v = raw.toLowerCase();
  if (v === 'min') return 'minimal';
  if (v === 'med') return 'medium';
  if (v === 'xhi' || v === 'x-high' || v === 'extra-high') return 'xhigh';
  if (v === 'maximum') return 'max';
  if (v === 'persist') return 'persistent';
  if ((THINKING_EFFORTS as string[]).includes(v)) return v as ThinkingEffort;
  return null;
};

const fastUnsupportedReason = (cap?: FastCapability): string => {
  if (cap?.status === 'unsupported') {
    const src = cap.source ? ` (${cap.source})` : '';
    return tr(
      `Fast mode is disabled for this model/route${src}.`,
      `当前模型/线路已禁用高速模式${src}。`,
    );
  }
  const src = cap?.source ? ` (${cap.source})` : '';
  return tr(
    `Fast mode is not supported or verified for this model/route${src}.`,
    `当前模型/线路不支持或尚未验证高速模式${src}。`,
  );
};

async function resolveDiffCwd(ctx: SlashContext): Promise<string | undefined> {
  if (ctx.activeWorkingDir) return ctx.activeWorkingDir;
  const conv = ctx.currentConversation;
  if (!conv) return undefined;
  try {
    const response = await backendFetch(
      `${backendBase()}/api/project-commands?session_id=${encodeURIComponent(conv)}`,
      { signal: AbortSignal.timeout(3_000) },
    );
    if (!response.ok) return undefined;
    const data = await response.json().catch(() => ({})) as { folder?: unknown };
    if (typeof data.folder === 'string' && data.folder.trim()) {
      return data.folder.trim();
    }
  } catch {
    /* fall back to CLI process cwd */
  }
  return undefined;
}

const PERMISSION_MODE_NAMES = ['bypass', 'auto', 'manual', 'plan'];

const normalizePermissionMode = (raw: string): PermissionMode | null => {
  const v = raw.toLowerCase();
  if (v === 'acceptedits' || v === 'accept-edits' || v === 'accept' || v === 'edits') return 'acceptEdits';
  if (v === 'unrestricted') return 'bypass';
  if (v === 'manual') return 'ask';
  if (v === 'ask' || v === 'plan' || v === 'auto' || v === 'bypass') return v;
  return null;
};

/** Everything /resume shows: the conversations, which of them run, and the computers they are on. */
export function refreshConversations(client: SlashContext['client']): void {
  client.send({ action: 'list_sessions', include_archived: false });
  client.send({ action: 'get_running_sessions' });
  client.send({ action: 'list_machines' });
}

export function handleSlash(line: string, ctx: SlashContext): boolean {
  const tokens = tokenize(line);
  if (tokens.length === 0 || !tokens[0]?.startsWith('/')) return false;
  const raw = tokens[0]!.slice(1).toLowerCase();
  const cmd = ALIASES[raw] ?? raw;
  const args = tokens.slice(1);

  switch (cmd) {
    case 'help':
      // slash commands run silently — no user echo
      ctx.pushSystem(helpText());
      return true;

    case 'keybindings':
      // With words (set, add, remove, reset) the worker's shared command
      // edits keybindings.json; the REPL follows the file and reloads.
      if (args.length > 0) return false;
      ctx.openPicker('shortcuts');
      return true;

    case 'clear':
      // Clearing only resets React state — Ink's <Static> already-printed
      // turns stay on the terminal scrollback. Type / for /welcome to
      // re-print the banner.
      ctx.clearCommitted();
      return true;

    case 'quit':
    case 'exit':
      ctx.exit();
      return true;

    case 'new': {
      ctx.newSession();
      ctx.pushSystem(tr('Started a new session.', '已开始新对话。'));
      return true;
    }

    case 'steer': {
      const message = args.join(' ').trim();
      if (!message) {
        ctx.pushSystem(tr('Usage: /steer <instruction>', '用法：/steer <instruction>'));
      } else if (!ctx.submitExecutionCommand?.('steer', { message })) {
        ctx.pushSystem(tr('Steer unavailable: no current execution version.', '无法使用 steer：没有当前执行版本。'));
      }
      return true;
    }

    case 'retry': {
      const checkpoint_id = args[0];
      if (!ctx.submitExecutionCommand?.('retry', checkpoint_id ? { checkpoint_id } : {})) {
        ctx.pushSystem(tr('Retry unavailable: no current execution version.', '无法重试：没有当前执行版本。'));
      }
      return true;
    }

    case 'fork': {
      // Explicit execution fork subcommand:
      //   /fork execution <checkpoint-id> <manifest-id> <proof-hash>
      if (args[0]?.toLowerCase() === 'execution') {
        if (args.length !== 4) {
          ctx.pushSystem(tr(
            'Usage: /fork execution <checkpoint-id> <manifest-id> <proof-hash>',
            '用法：/fork execution <checkpoint-id> <manifest-id> <proof-hash>',
          ));
          return true;
        }
        if (!ctx.submitExecutionCommand?.('fork', {
          checkpoint_id: args[1]!, manifest_id: args[2]!, proof_hash: args[3]!,
        })) {
          ctx.pushSystem(tr('Fork unavailable: no current execution version.', '无法使用 fork：没有当前执行版本。'));
        }
        return true;
      }
      // Backward-compatible 3-arg execution fork when an execution version is active.
      if (args.length === 3 && ctx.submitExecutionCommand) {
        if (ctx.submitExecutionCommand('fork', {
          checkpoint_id: args[0]!, manifest_id: args[1]!, proof_hash: args[2]!,
        })) {
          return true;
        }
        if (!ctx.currentConversation) {
          ctx.pushSystem(tr('Fork unavailable: no current execution version.', '无法使用 fork：没有当前执行版本。'));
          return true;
        }
      }
      // Default ergonomic conversation fork: /fork [name]
      const conv = ctx.currentConversation;
      if (!conv) {
        ctx.pushSystem(tr('No active conversation to fork.', '没有可分支的活动对话。'));
        return true;
      }
      const title = args.join(' ').trim() || undefined;
      void backendFetch(`${backendBase()}/api/chat/branch_session`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          session_id: conv,
          ...(title ? { title } : {}),
          ...(ctx.currentBranchId ? { branch_id: ctx.currentBranchId } : {}),
        }),
      })
        .then(async (response) => {
          const data = await response.json().catch(() => ({})) as {
            ok?: boolean; new_session_id?: string; title?: string; error?: string;
          };
          if (!response.ok || !data.ok || !data.new_session_id) {
            throw new Error(data.error || `HTTP ${response.status}`);
          }
          const label = data.title ? `${data.new_session_id} (${data.title})` : data.new_session_id;
          const notice = tr(`Forked conversation → ${label}`, `已创建对话分支 → ${label}`);
          if (ctx.openConversation) {
            ctx.openConversation(data.new_session_id, notice);
          } else {
            ctx.pushSystem(notice);
          }
        })
        .catch((error) => ctx.pushSystem(tr(`Fork failed: ${requestError(error)}`, `创建分支失败：${requestError(error)}`)));
      return true;
    }

    case 'attended':
    case 'unattended': {
      // Toggle whether the agent may ask you questions on this session.
      const conv = ctx.currentConversation;
      if (!conv) { ctx.pushSystem(tr('No active session.', '没有活动对话。')); return true; }
      const on = cmd === 'attended'
        ? (args[0] !== 'off')   // /attended [on|off], default on
        : false;                // /unattended
      ctx.client.send({ action: 'set_attended', session_id: conv, attended: on });
      return true;
    }

    case 'session': {
      const lines = [
        tr(`agent          : ${ctx.currentAgent ?? '—'}`, `Agent          ：${ctx.currentAgent ?? '—'}`),
        tr(`model          : ${ctx.currentModel ?? '—'}`, `模型           ：${ctx.currentModel ?? '—'}`),
        tr(`conversation   : ${ctx.currentConversation ?? '(new)'}`, `对话           ：${ctx.currentConversation ?? '(new)'}`),
      ];
      // slash commands run silently — no user echo
      ctx.pushSystem(lines.join('\n'));
      return true;
    }

    case 'jobs': {
      if (args[0]) {
        ctx.client.send({ action: 'get_job', job_id: args[0] });
      } else {
        const conv = ctx.currentConversation;
        if (!conv) { ctx.pushSystem(tr('No active session.', '没有活动对话。')); return true; }
        ctx.client.send({
          action: 'list_jobs',
          session_id: conv,
        });
        ctx.openPicker('jobs');
      }
      return true;
    }

    case 'agents': {
      // slash commands run silently — no user echo
      ctx.client.send({ action: 'list_agents' });
      ctx.pushSystem(tr('Listing agents… (see sidebar update once received)', '正在列出 Agent…（收到后显示在侧栏）'));
      return true;
    }

    case 'connections': {
      // slash commands run silently — no user echo
      ctx.client.send({ action: 'list_channel_bindings' });
      ctx.pushSystem(tr('Listing channel bindings…', '正在列出渠道绑定…'));
      return true;
    }

    case 'aliases':
    case 'sessions': {
      // slash commands run silently — no user echo
      if (cmd === 'aliases') {
        ctx.requestAliasesPrint?.();
      }
      ctx.client.send({
        action: cmd === 'aliases' ? 'list_session_aliases' : 'list_sessions',
      });
      ctx.pushSystem(tr(`Requested ${cmd}.`, `已请求 ${cmd}。`));
      return true;
    }

    case 'attach': {
      // slash commands run silently — no user echo
      if (args.length < 3) {
        ctx.pushSystem(attachUsage());
        return true;
      }
      const [channel, account_id, peer] = args as [string, string, string];
      // Server lazy-creates the SessionDB row when missing — see
      // attach_session WS handler. So if currentConversation is
      // unset, we send empty and the UI updates once a chat lands.
      // Honest messaging without forcing a dummy turn first.
      ctx.client.send({
        action: 'attach_session',
        channel,
        account_id,
        peer,
        session_id: ctx.currentConversation ?? '',
        peer_kind: 'direct',
        peer_id: peer,
      });
      ctx.pushSystem(
        ctx.currentConversation
          ? tr(`Attached ${channel}:${account_id}:${peer} → ${ctx.currentConversation}`, `已绑定 ${channel}:${account_id}:${peer} → ${ctx.currentConversation}`)
          : tr(`Attached ${channel}:${account_id}:${peer}. Open a chat or wait for `, `已绑定 ${channel}:${account_id}:${peer}。请打开一个对话，或等待`) +
            tr(`inbound — the session will materialize on first message.`, '收到消息，首条消息到达时会创建对话。'),
      );
      return true;
    }

    case 'detach': {
      // slash commands run silently — no user echo
      if (args.length < 3) {
        ctx.pushSystem(detachUsage());
        return true;
      }
      const [channel, account_id, peer] = args as [string, string, string];
      ctx.client.send({ action: 'detach_session', channel, account_id, peer });
      ctx.pushSystem(tr(`Detached ${channel}:${account_id}:${peer}`, `已解除绑定 ${channel}:${account_id}:${peer}`));
      return true;
    }

    case 'agent': {
      // /agent with no arg → picker; /agent inspect → details; /agent <id> → switch.
      if (args.length < 1) {
        ctx.openPicker('agent');
        return true;
      }
      if (args[0] === 'inspect' || args[0] === 'info' || args[0] === 'show') {
        ctx.showAgentInfo();
        return true;
      }
      const id = args[0]!;
      ctx.client.send({ action: 'set_default_agent', id });
      ctx.pushSystem(tr(`Set default agent → ${id}`, `默认 Agent 已设为 ${id}`));
      return true;
    }

    case 'model': {
      // /model with no arg → picker; /model <id> → direct switch.
      if (args.length < 1) {
        ctx.openPicker('model');
        return true;
      }
      ctx.switchModel(args.join(' '));
      return true;
    }

    case 'fetch-models':
    case 'fetch_models': {
      // /fetch-models <provider> — auto-discover models for a provider.
      // Hits the REST endpoint the settings UI uses; persists results
      // to custom_models in ~/.agentic/config.json. Next /model picker
      // will include the newly fetched models.
      if (args.length < 1) {
        ctx.pushSystem(tr('Usage: /fetch-models <provider>  (e.g. anthropic, google, openai)', '用法：/fetch-models <provider>（例如 anthropic、google、openai）'));
        return true;
      }
      const provider = args[0]!;
      const base = backendBase();
      ctx.pushSystem(tr(`Fetching models for ${provider}...`, `正在获取 ${provider} 的模型…`));
      void backendFetch(`${base}/api/providers/${encodeURIComponent(provider)}/fetch-models`, {
        method: 'POST',
      })
        .then((r) => r.json())
        .then((d: any) => {
          if (d?.error) {
            ctx.pushSystem(tr(`Fetch failed: ${d.error}`, `获取失败：${d.error}`));
          } else {
            ctx.pushSystem(
              tr(`${provider}: fetched ${d.fetched} models, added ${d.added} new `, `${provider}：获取到 ${d.fetched} 个模型，新增 ${d.added} 个`) +
              tr(`(total custom: ${d.total_custom})`, `（自定义模型共 ${d.total_custom} 个）`),
            );
          }
        })
        .catch((e) => ctx.pushSystem(tr(`Fetch error: ${e}`, `获取出错：${e}`)));
      return true;
    }

    case 'effort': {
      if (!ctx.setThinkingEffort) {
        ctx.pushSystem(tr('/effort is not available in this screen.', '此界面不能使用 /effort。'));
        return true;
      }
      if (args.length < 1) {
        ctx.openPicker('effort');
        return true;
      }
      const allowed = ctx.availableThinkingEfforts !== undefined
        ? (ctx.availableThinkingEfforts.length > 0 ? ctx.availableThinkingEfforts : (['off'] as readonly ThinkingEffort[]))
        : THINKING_EFFORTS;
      const effort = normalizeThinkingEffort(args[0]!);
      if (!effort) {
        ctx.pushSystem(tr(
          `Unknown effort '${args[0]}'. Use one of: ${allowed.join(', ')}`,
          `未知的思考强度“${args[0]}”。可用值：${allowed.join(', ')}`,
        ));
        return true;
      }
      if (ctx.availableThinkingEfforts !== undefined && !allowed.includes(effort)) {
        ctx.pushSystem(
          ctx.availableThinkingEfforts.length === 0
            ? tr(
              `The active model does not support thinking effort '${effort}' (only off).`,
              `当前模型不支持思考强度“${effort}”（仅支持 off）。`,
            )
            : tr(
              `Effort '${effort}' is not supported by the active model. Supported: ${allowed.join(', ')}`,
              `当前模型不支持思考强度“${effort}”。可用值：${allowed.join(', ')}`,
            ),
        );
        return true;
      }
      ctx.setThinkingEffort(effort);
      ctx.pushSystem(tr(`Thinking effort set to ${effort}.`, `思考强度已设为 ${effort}。`));
      return true;
    }

    case 'fast': {
      if (!ctx.setFastMode) {
        ctx.pushSystem(tr('/fast is not available in this screen.', '此界面不能使用 /fast。'));
        return true;
      }
      const rawArg = (args[0] ?? '').toLowerCase();
      if (rawArg === 'status') {
        const state = ctx.fastMode ? tr('on (priority)', '开（priority）') : tr('off', '关');
        const cap = ctx.fastCapability?.status
          ? ` · ${ctx.fastCapability.status}${ctx.fastCapability.source ? ` (${ctx.fastCapability.source})` : ''}`
          : '';
        ctx.pushSystem(tr(`Fast mode: ${state}${cap}`, `高速模式：${state}${cap}`));
        return true;
      }
      let next: boolean;
      if (!rawArg) {
        next = !ctx.fastMode;
      } else if (['on', 'true', '1', 'priority', 'enable'].includes(rawArg)) {
        next = true;
      } else if (['off', 'false', '0', 'default', 'standard', 'disable'].includes(rawArg)) {
        next = false;
      } else {
        ctx.pushSystem(tr('Usage: /fast [on|off|status]', '用法：/fast [on|off|status]'));
        return true;
      }
      if (next && ctx.fastSupported === false) {
        ctx.pushSystem(fastUnsupportedReason(ctx.fastCapability));
        return true;
      }
      ctx.setFastMode(next);
      ctx.pushSystem(
        next
          ? tr('Fast mode enabled (service_tier: priority).', '已开启高速模式（service_tier: priority）。')
          : tr('Fast mode disabled.', '已关闭高速模式。'),
      );
      return true;
    }

    case 'permissions': {
      if (!ctx.setPermissionMode) {
        ctx.pushSystem(tr('/permissions is not available in this screen.', '此界面不能使用 /permissions。'));
        return true;
      }
      if (args.length < 1) {
        ctx.openPicker('permission');
        return true;
      }
      const mode = normalizePermissionMode(args[0]!);
      if (!mode) {
        ctx.pushSystem(tr(`Unknown permission mode '${args[0]}'. Use one of: ${PERMISSION_MODE_NAMES.join(', ')}`, `未知的权限模式“${args[0]}”。可用值：${PERMISSION_MODE_NAMES.join(', ')}`));
        return true;
      }
      ctx.setPermissionMode(mode);
      ctx.pushSystem(tr(`Permission mode change requested: ${mode}.`, `已请求更改权限模式：${mode}。`));
      return true;
    }

    case 'resume': {
      // Refresh the conversation list before opening the picker — the
      // server's list_sessions action returns BOTH in-memory webui
      // sessions AND on-disk per-agent sessions (where channel-bound
      // chats live). Without this refresh the picker only shows the
      // history_list captured at connect time, which omits any
      // wechat / telegram sessions started by the channels worker.
      refreshConversations(ctx.client);
      ctx.openPicker('resume');
      return true;
    }

    case 'search': {
      // Two modes:
      //   /search                 → falls back to the resume picker (title
      //                              filter only — kept for muscle-memory)
      //   /search <query…>        → SessionDB FTS5 across every session's
      //                              messages; results land via WS as a
      //                              ``search_results`` envelope and the
      //                              picker is opened with those rows
      const query = args.join(' ').trim();
      if (!query) {
        refreshConversations(ctx.client);
        ctx.openPicker('resume');
        return true;
      }
      ctx.client.send({
        action: 'search_messages',
        query,
        limit: 50,
      } as never);
      ctx.pushSystem(tr(`Searching for "${query}"…`, `正在搜索“${query}”…`));
      // Picker opens when the search_results envelope arrives — see
      // ws/client.ts handler for that frame type.
      return true;
    }

    case 'channel': {
      // /channel rm <chan> <account_id>  → 删除一个 channel account
      //   (及其所有 binding). 之前要回 CLI 跑
      //   `openprogram channels accounts rm`, 现在 TUI 直接做.
      if (args[0] === 'rm' || args[0] === 'remove' || args[0] === 'delete') {
        if (args.length < 3) {
          ctx.pushSystem(tr('Usage: /channel rm <channel> <account_id>', '用法：/channel rm <channel> <account_id>'));
          return true;
        }
        const [, channel, account_id] = args as [string, string, string];
        ctx.client.send({
          action: 'remove_channel_account',
          channel,
          account_id,
        } as never);
        ctx.pushSystem(tr(`Removing ${channel}:${account_id}...`, `正在移除 ${channel}:${account_id}…`));
        return true;
      }
      // No-arg: multi-step picker → channel → account → bind action.
      ctx.client.send({ action: 'list_channel_accounts' });
      ctx.openPicker('channel');
      return true;
    }

    case 'bell': {
      const on = ctx.toggleBell();
      ctx.pushSystem(tr(`Terminal bell on long turns: ${on ? 'on' : 'off'}`, `长时间任务完成时响铃：${on ? 'on' : 'off'}`));
      return true;
    }

    case 'language': {
      const name = args[0]?.toLowerCase();
      if (!name) {
        ctx.openPicker('language');
        return true;
      }
      const chosen = { 中文: 'zh', chinese: 'zh', english: 'en', 英文: 'en', 自动: 'auto' }[name] ?? name;
      if (!LANGUAGES.includes(chosen as LanguageSetting)) {
        ctx.pushSystem(tr(`Unknown language '${args[0]}'. Usage: /language [en|zh|auto]`, `未知语言“${args[0]}”。用法：/language [en|zh|auto]`));
        return true;
      }
      void chooseLanguage(chosen as LanguageSetting, ctx.pushSystem);
      return true;
    }

    case 'theme': {
      // /theme            → picker
      // /theme <name>     → direct switch (dark / dark-dim / light / light-dim)
      if (args.length < 1) {
        ctx.openPicker('theme');
        return true;
      }
      const name = args[0]!;
      const ok = ctx.setTheme?.(name) ?? false;
      ctx.pushSystem(
        ok
          ? tr(`Theme set to ${name}.`, `主题已设为 ${name}。`)
          : tr(`Unknown theme '${name}'. Try /theme to pick from a list.`, `未知主题“${name}”。用 /theme 从列表中选择。`),
      );
      return true;
    }

    case 'style': {
      // /style          → list styles, marking the active one
      // /style <name>   → switch
      // The style is a schema-declared setting, so both directions go
      // through /api/settings like every other config row.
      const url = `${backendBase()}/api/settings`;
      const readStyle = async (): Promise<{ value: string; choices: string[] }> => {
        const response = await backendFetch(url);
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const data = await response.json() as { settings?: SettingRow[] };
        const row = (data.settings ?? []).find((s) => s.key === 'agent.output_style');
        if (!row) throw new Error(tr('agent.output_style is not available on this server', '此服务器不提供 agent.output_style'));
        return { value: String(row.value ?? 'default'), choices: row.choices ?? [] };
      };
      if (args.length < 1) {
        void readStyle()
          .then(({ value, choices }) => {
            const names = choices.length ? choices : [value];
            ctx.pushSystem(
              tr(`Output style (how replies are written):\n${names
                .map((n) => `${n === value ? '●' : '○'} ${n}`)
                .join('\n')}\n\nSwitch with /style <name>.`, `输出风格（回复的写作方式）：\n${names
                .map((n) => `${n === value ? '●' : '○'} ${n}`)
                .join('\n')}\n\n用 /style <name> 切换。`),
            );
          })
          .catch((error) => ctx.pushSystem(tr(`Style list failed: ${requestError(error)}`, `无法获取风格列表：${requestError(error)}`)));
        return true;
      }
      const wanted = args[0]!;
      void readStyle()
        .then(async ({ choices }) => {
          if (choices.length && !choices.includes(wanted)) {
            ctx.pushSystem(
              tr(`Unknown style '${wanted}'. Available: ${choices.join(', ')}`, `未知风格“${wanted}”。可用：${choices.join(', ')}`),
            );
            return;
          }
          const response = await backendFetch(url, {
            method: 'POST',
            headers: { 'content-type': 'application/json' },
            body: JSON.stringify({ key: 'agent.output_style', value: wanted }),
          });
          const result = await response.json() as { error?: string };
          if (!response.ok || result.error) {
            throw new Error(result.error ?? `HTTP ${response.status}`);
          }
          ctx.pushSystem(
            wanted === 'default'
              ? tr('Output style set to default (no extra guidance).', '输出风格已设为默认（无附加说明）。')
              : tr(`Output style set to ${wanted}. Applies from the next turn.`, `输出风格已设为 ${wanted}，从下一轮起生效。`),
          );
        })
        .catch((error) => ctx.pushSystem(tr(`Style change failed: ${requestError(error)}`, `更改风格失败：${requestError(error)}`)));
      return true;
    }

    case 'welcome': {
      ctx.showWelcome();
      return true;
    }

    case 'export': {
      ctx.exportTranscript(args[0]).then(
        (path) => ctx.pushSystem(tr(`Exported transcript → ${path}`, `对话记录已导出到 ${path}`)),
        (e: Error) => ctx.pushSystem(tr(`Export failed: ${e.message}`, `导出失败：${e.message}`)),
      );
      return true;
    }

    case 'cost': {
      // Token + cost stats live in the BottomBar; surface the latest here.
      ctx.pushSystem(
        tr('Current token usage is shown on the bottom bar. ↓ input, ↑ output.', '当前 token 用量显示在底栏。↓ 输入，↑ 输出。'),
      );
      return true;
    }

    case 'web': {
      // Open the local web UI, authenticated. The browser gets the
      // fragment-bootstrap URL (token in the fragment, never sent to a
      // server); the transcript only ever shows the token-free URL.
      try {
        const urls = webUiUrls();
        if (urls) {
          openInBrowser(urls.bootstrap);
          ctx.pushSystem(tr(`Web UI: ${urls.display}`, `网页界面：${urls.display}`));
        } else {
          ctx.pushSystem(tr('Could not determine the web UI URL — no verified backend endpoint.', '无法确定 Web UI 的地址：没有已验证的后端端点。'));
        }
      } catch (e) {
        ctx.pushSystem(tr(`/web failed: ${(e as Error).message}`, `/web 失败：${(e as Error).message}`));
      }
      return true;
    }

    case 'init': {
      if (!ctx.submitChat) {
        ctx.pushSystem(tr('Init is unavailable in this terminal session.', '此终端会话不能使用 init。'));
        return true;
      }
      ctx.submitChat(INIT_PROMPT);
      return true;
    }

    case 'login': {
      const target = (args[0] ?? '').toLowerCase();
      // Claude subscription accounts — full in-TUI management (add via
      // browser login, activate / deactivate / rename / remove). No raw
      // commands: this opens the same panel the web Settings page has.
      if (!target || target === 'claude' || target === 'claude-code' || target === 'accounts') {
        ctx.openClaudeAccounts();
        return true;
      }
      // Chat channels have their own guided picker (account → QR / token).
      if (['wechat', 'telegram', 'discord', 'slack'].includes(target)) {
        ctx.openPicker('channel');
        return true;
      }
      // Any other target is a provider id — open the same in-TUI account panel
      // generically (list / add / activate / rename / remove). Add runs the
      // shared login flow (OAuth / device-code / import-from-CLI / API key)
      // right here, no punting to the web UI.
      ctx.openProviderAccounts(target);
      return true;
    }

    case 'logout': {
      // For claude-code, "log out" = deactivate / remove an account, which
      // the in-TUI panel does. Open it rather than printing a shell command.
      ctx.openClaudeAccounts();
      return true;
    }

    case 'diff': {
      // Show the working-tree diff in the active worktree / project folder.
      // Pass each tokenized argument individually so flags like `/diff --stat HEAD~1` work.
      void resolveDiffCwd(ctx)
        .then((cwd) => {
          execFile(
            'git',
            ['diff', ...args],
            {
              ...(cwd ? { cwd } : {}),
              encoding: 'utf8',
              maxBuffer: 1024 * 1024,
              timeout: 15_000,
            },
            (error, stdout, stderr) => {
              if (error && (stderr ?? '').trim()) {
                ctx.pushSystem(`git diff: ${stderr.trim()}`);
                return;
              }
              if (error && !(stdout ?? '').trim()) {
                ctx.pushSystem(tr(`/diff failed: ${error.message}`, `/diff 失败：${error.message}`));
                return;
              }
              const text = (stdout ?? '').trimEnd();
              if (!text) {
                ctx.pushSystem(tr('No working-tree changes.', '工作树没有更改。'));
                return;
              }
              const lines = text.split('\n');
              const cap = 400;
              const shown = lines.slice(0, cap).join('\n');
              const tail = lines.length > cap ? tr(`\n… (+${lines.length - cap} more lines)`, `\n…（另有 ${lines.length - cap} 行）`) : '';
              ctx.pushSystem(`${shown}${tail}`);
            },
          );
        })
        .catch((e) => {
          ctx.pushSystem(tr(`/diff failed: ${requestError(e)}`, `/diff 失败：${requestError(e)}`));
        });
      return true;
    }

    case 'config': {
      // Open the in-TUI settings editor. Ask the worker for the current
      // schema-resolved settings, then show the panel (pickerRouter renders
      // SettingsPanel from settingsRows; useWsEvents fills it on `settings`).
      ctx.client.send({ action: 'get_settings', session_id: ctx.currentConversation });
      ctx.openPicker('settings');
      return true;
    }

    case 'sandbox': {
      const conv = ctx.currentConversation;
      ctx.client.send({ action: 'sandbox', session_id: conv ?? '' });
      return true;
    }

    case 'context': {
      const conv = ctx.currentConversation;
      if (!conv) {
        ctx.pushSystem(tr('No conversation yet: the context is empty.', '还没有对话：上下文为空。'));
        return true;
      }
      void backendFetch(`${backendBase()}/api/sessions/${encodeURIComponent(conv)}/context`)
        .then(async (response) => {
          const data = await response.json().catch(() => ({})) as Record<string, any>;
          if (!response.ok || data.error) throw new Error(data.error ?? data.detail ?? `HTTP ${response.status}`);
          ctx.pushSystem(contextBreakdownText(data));
        })
        .catch((error) => ctx.pushSystem(tr(`Context failed: ${requestError(error)}`, `读取上下文失败：${requestError(error)}`)));
      return true;
    }

    case 'review': {
      if (!ctx.submitChat) {
        ctx.pushSystem(tr('Review is unavailable in this terminal session.', '此终端会话不能使用 review。'));
        return true;
      }
      ctx.submitChat(reviewPrompt(args.join(' ')));
      return true;
    }

    case 'memory': {
      const [verb = 'status', path, ...rest] = args;
      const base = `${backendBase()}/api/memory`;
      const report = (label: string, operation: Promise<Response>, render: (data: any) => string) => {
        void operation
          .then(async (response) => {
            const data = await response.json().catch(() => ({})) as Record<string, any>;
            if (!response.ok) throw new Error(data.error ?? data.detail ?? `HTTP ${response.status}`);
            ctx.pushSystem(render(data));
          })
          .catch((error) => ctx.pushSystem(tr(`${label} failed: ${requestError(error)}`, `${label}失败：${requestError(error)}`)));
      };
      if (verb === 'status') {
        report(tr('Memory status', '读取记忆状态'), backendFetch(`${base}/status`), (data) =>
          tr(`Memory status\n${JSON.stringify(data, null, 2)}`, `记忆状态\n${JSON.stringify(data, null, 2)}`));
        return true;
      }
      if (verb === 'list') {
        report(tr('Memory list', '读取记忆列表'), backendFetch(`${base}/topics`), (data) => {
          const topics = Array.isArray(data) ? data : [];
          return topics.length
            ? tr(`Memory topics:\n${topics.map((topic) => `• ${topic.path}${topic.title ? ` — ${topic.title}` : ''}`).join('\n')}`, `记忆主题：\n${topics.map((topic) => `• ${topic.path}${topic.title ? ` — ${topic.title}` : ''}`).join('\n')}`)
            : tr('Memory topics: none.', '记忆主题：无。');
        });
        return true;
      }
      if (verb === 'recall' || verb === 'search') {
        const query = [path, ...rest].filter(Boolean).join(' ');
        if (!query) {
          ctx.pushSystem(tr('Usage: /memory recall <query>', '用法：/memory recall <query>'));
          return true;
        }
        report(
          tr('Memory recall', '检索记忆'),
          backendFetch(`${base}/refs?q=${encodeURIComponent(query)}&limit=8`),
          (data) => {
            const rows = Array.isArray(data) ? data : [];
            return rows.length
              ? rows.map((row) => `--- topics/${row.topic_path}#^${row.memory_id}\n${row.content}`).join('\n\n')
              : tr(`No memories matched ${JSON.stringify(query)}.`, `没有与 ${JSON.stringify(query)} 匹配的记忆。`);
          },
        );
        return true;
      }
      if (verb === 'show') {
        if (!path) {
          ctx.pushSystem(tr('Usage: /memory show <topic-path|core>', '用法：/memory show <topic-path|core>'));
          return true;
        }
        const url = path === 'core'
          ? `${base}/core`
          : `${base}/topics/${encodeURIComponent(path)}`;
        report(tr('Memory show', '显示记忆'), backendFetch(url), (data) =>
          tr(`Memory ${path}\n\n${String(data.content ?? '')}`, `记忆 ${path}\n\n${String(data.content ?? '')}`));
        return true;
      }
      if (verb === 'edit' || verb === 'set') {
        const content = rest.join(' ');
        if (!path || !content) {
          ctx.pushSystem(tr('Usage: /memory edit <topic-path|core> <content> (quote content with spaces; use alt+enter for newlines)', '用法：/memory edit <topic-path|core> <content>（内容含空格时加引号；换行用 alt+enter）'));
          return true;
        }
        const url = path === 'core'
          ? `${base}/core`
          : `${base}/topics/${encodeURIComponent(path)}`;
        report(
          tr('Memory edit', '编辑记忆'),
          backendFetch(url, {
            method: 'PUT',
            headers: { 'content-type': 'application/json' },
            body: JSON.stringify({ content }),
          }),
          (data) => tr(`Memory ${path} saved.${data.warning ? tr(`\nWarning: ${data.warning}`, `\n警告：${data.warning}`) : ''}`, `记忆 ${path} 已保存。${data.warning ? tr(`\nWarning: ${data.warning}`, `\n警告：${data.warning}`) : ''}`),
        );
        return true;
      }
      ctx.pushSystem(tr('Usage: /memory [status|list|recall|show|edit]', '用法：/memory [status|list|recall|show|edit]'));
      return true;
    }

    case 'compact': {
      const session_id = ctx.currentConversation;
      if (!session_id) {
        ctx.pushSystem(tr('No active session to compact.', '没有可压缩的活动对话。'));
        return true;
      }
      ctx.client.send({ action: 'compact', session_id });
      return true;
    }

    case 'doctor': {
      void backendFetch(`${backendBase()}/api/doctor`)
        .then(async (response) => {
          if (!response.ok) throw new Error(`HTTP ${response.status}`);
          const data = await response.json() as {
            results: Array<{ ok: boolean; label: string; detail: string; optional?: boolean; status?: string }>;
            all_ok: boolean;
          };
          const results = data.results.map(
            (result) => `${result.optional && result.status !== 'granted' ? 'i' : result.ok ? '✓' : '✗'} ${result.label} - ${result.detail}`,
          );
          ctx.pushSystem(
            tr(`Doctor report\n\n${results.join('\n')}\n\n${data.all_ok ? tr('All checks passed.', '所有检查均已通过。') : tr('Some checks failed.', '部分检查未通过。')}`, `诊断报告\n\n${results.join('\n')}\n\n${data.all_ok ? tr('All checks passed.', '所有检查均已通过。') : tr('Some checks failed.', '部分检查未通过。')}`),
          );
        })
        .catch((error) => ctx.pushSystem(tr(`Doctor check failed: ${requestError(error)}`, `诊断失败：${requestError(error)}`)));
      return true;
    }

    case 'mcp': {
      const [verb = 'list', name] = args;
      const base = `${backendBase()}/api/mcp/servers`;
      if (verb === 'list') {
        void backendFetch(base)
          .then(async (response) => {
            if (!response.ok) throw new Error(`HTTP ${response.status}`);
            const data = await response.json() as { servers?: McpServer[] };
            const servers = data.servers ?? [];
            ctx.pushSystem(servers.length
              ? tr(`MCP servers:\n${servers.map(serverLine).join('\n')}`, `MCP 服务器：\n${servers.map(serverLine).join('\n')}`)
              : tr('MCP servers: none configured. /mcp connect lists services to connect.', 'MCP 服务器：尚未配置。/mcp connect 可列出可连接的服务。'));
          })
          .catch((error) => ctx.pushSystem(tr(`MCP list failed: ${requestError(error)}`, `无法获取 MCP 列表：${requestError(error)}`)));
        return true;
      }
      if (verb === 'show') {
        if (!name) {
          ctx.pushSystem(tr('Usage: /mcp show <name>', '用法：/mcp show <name>'));
          return true;
        }
        void backendFetch(`${base}/${encodeURIComponent(name)}`)
          .then(async (response) => {
            if (!response.ok) throw new Error(`HTTP ${response.status}`);
            ctx.pushSystem(serverText(await response.json() as McpServer));
          })
          .catch((error) => ctx.pushSystem(tr(`MCP show failed: ${requestError(error)}`, `显示 MCP 服务器失败：${requestError(error)}`)));
        return true;
      }
      if (verb === 'restart' || verb === 'enable' || verb === 'disable') {
        if (!name) {
          ctx.pushSystem(tr(`Usage: /mcp ${verb} <name>`, `用法：/mcp ${verb} <name>`));
          return true;
        }
        if (verb !== 'disable') {
          const done = verb === 'restart' ? tr('restarted', '已重新启动') : tr('enabled', '已启用');
          void connectServer(name, { path: `/api/mcp/servers/${encodeURIComponent(name)}/${verb}`, method: 'POST' }, ctx.pushSystem, done);
          return true;
        }
        void backendFetch(`${base}/${encodeURIComponent(name)}/${verb}`, { method: 'POST' })
          .then((response) => {
            if (!response.ok) throw new Error(`HTTP ${response.status}`);
            ctx.pushSystem(tr(`MCP server ${name} ${verb}d.`, `MCP 服务器 ${name}：已停用。`));
          })
          .catch((error) => ctx.pushSystem(tr(`MCP ${verb} failed for ${name}: ${requestError(error)}`, `对 ${name} 执行 MCP ${verb} 失败：${requestError(error)}`)));
        return true;
      }
      if (verb === 'cancel') {
        if (name) void cancelSignIn(name, ctx.pushSystem);
        else ctx.pushSystem(tr('Usage: /mcp cancel <name>  (stop waiting for a sign-in)', '用法：/mcp cancel <name>（停止等待登录）'));
        return true;
      }
      if (verb === 'signin') {
        if (name) void signInAgain(name, ctx.pushSystem);
        else ctx.pushSystem(tr('Usage: /mcp signin <name>  (sign in again, also with another account)', '用法：/mcp signin <name>（重新登录，也可换用其他账号）'));
        return true;
      }
      if (verb === 'add') {
        if (!name) {
          ctx.pushSystem(tr('Usage: /mcp add <name> <command> [args…] [--env KEY=VALUE] [--timeout N] [--disabled]\n', '用法：/mcp add <name> <command> [args…] [--env KEY=VALUE] [--timeout N] [--disabled]\n')
            + tr('       /mcp add <name> <https://address> [--bearer TOKEN] [--disabled]   a remote server; without a token it signs in in the browser', '      /mcp add <name> <https://address> [--bearer TOKEN] [--disabled]   远程服务器；没有 token 时在浏览器中登录'));
          return true;
        }
        const command: string[] = [];
        const env: Record<string, string> = {};
        let timeout = 30;
        let enabled = true;
        let token = '';
        const isAddress = (value = '') => /^https?:\/\//i.test(value);
        for (let i = 2; i < args.length; i++) {
          const value = args[i]!;
          if (value === '--disabled') {
            enabled = false;
          } else if (value === '--timeout' && args[i + 1]) {
            timeout = Number(args[++i]);
          } else if (value === '--bearer' && args[i + 1] && (!command.length || isAddress(command[0]))) {
            // After a command it is one of the command's own arguments.
            token = args[++i]!;
          } else if (value === '--env' && args[i + 1]) {
            const item = args[++i]!;
            const split = item.indexOf('=');
            if (split <= 0) {
              ctx.pushSystem(tr(`Invalid --env value: ${item}. Expected KEY=VALUE.`, `--env 的值无效：${item}。应为 KEY=VALUE。`));
              return true;
            }
            env[item.slice(0, split)] = item.slice(split + 1);
          } else {
            command.push(value);
          }
        }
        if (!command.length || !Number.isFinite(timeout) || timeout <= 0) {
          ctx.pushSystem(tr('MCP add requires a command and a positive --timeout.', '/mcp add 需要一个命令，且 --timeout 应为正数。'));
          return true;
        }
        const isRemote = isAddress(command[0]);
        if (isRemote && command.length > 1) {
          ctx.pushSystem(tr(`Not added: nothing but options follows an address, and here ${command.slice(1).join(' ')} does.`, `未添加：地址后面只能跟选项，而这里还有 ${command.slice(1).join(' ')}。`));
          return true;
        }
        if (token && !isRemote) {
          ctx.pushSystem(tr('Not added: --bearer is for an address. Write an option of the command after the command.', '未添加：--bearer 只用于地址。命令自己的选项请写在命令之后。'));
          return true;
        }
        void connectServer(name, {
          path: '/api/mcp/servers', method: 'POST',
          body: isRemote
            ? { name, type: 'http', url: command[0], auth: token ? { kind: 'bearer', token } : { kind: 'oauth', client_name: 'OpenProgram' }, enabled, timeout_seconds: timeout }
            : { name, type: 'local', command, env, enabled, timeout_seconds: timeout },
        }, ctx.pushSystem, 'added');
        return true;
      }
      if (verb === 'edit') {
        const [field, ...values] = args.slice(2);
        if (!name || !field || !values.length) {
          ctx.pushSystem(tr('Usage: /mcp edit <name> <command|timeout|tool-timeout|enabled|keep-running|idle-minutes|url|env|project|cwd> <value…>\n', '用法：/mcp edit <name> <command|timeout|tool-timeout|enabled|keep-running|idle-minutes|url|env|project|cwd> <value…>\n')
            + tr('project takes a name or a folder, or `all`; cwd, tool-timeout and idle-minutes take `default` too.', 'project 接受名称、文件夹或 `all`；cwd、tool-timeout 和 idle-minutes 也接受 `default`。'));
          return true;
        }
        let body: Record<string, unknown> | null = null;
        if (field === 'project') {
          void projectNamed(ctx.client, values.join(' ')).then((project) => {
            if ('error' in project) ctx.pushSystem(tr(`MCP edit failed for ${name}: ${project.error}`, `编辑 MCP 服务器 ${name} 失败：${project.error}`));
            else void connectServer(name, { path: `/api/mcp/servers/${encodeURIComponent(name)}`, method: 'PATCH', body: { projects: project.ids } }, ctx.pushSystem, 'updated');
          });
          return true;
        }
        if (field === 'cwd') body = { cwd: values[0] === 'default' ? '' : resolve(expandHome(values.join(' '))) };
        if (field === 'command') body = { type: 'local', command: values };
        const isDefault = /^(tool-timeout|idle-minutes)$/.test(field) && values[0] === 'default';
        const seconds = isDefault ? null : Number(values[0]);
        if (field === 'timeout') body = { timeout_seconds: seconds };
        if (field === 'tool-timeout') body = { tool_timeout_seconds: seconds };
        if (field === 'idle-minutes') body = { idle_minutes: seconds };
        if (field === 'keep-running' && /^(on|off|true|false)$/i.test(values[0]!)) {
          body = { keep_running: /^(on|true)$/i.test(values[0]!) };
        }
        if (field === 'enabled' && /^(true|false)$/i.test(values[0]!)) {
          body = { enabled: values[0]!.toLowerCase() === 'true' };
        }
        if (field === 'url') body = { url: values.join(' ') };
        if (field === 'env') {
          const split = values[0]!.indexOf('=');
          if (split > 0) body = { env: { [values[0]!.slice(0, split)]: values[0]!.slice(split + 1) } };
        }
        if (!body || (/timeout$|^idle/.test(field) && seconds !== null && !(Number.isFinite(seconds) && seconds > 0))) {
          ctx.pushSystem(tr(`Invalid MCP edit field/value: ${field} ${values.join(' ')}`, `MCP 编辑字段或值无效：${field} ${values.join(' ')}`));
          return true;
        }
        void connectServer(name, { path: `/api/mcp/servers/${encodeURIComponent(name)}`, method: 'PATCH', body }, ctx.pushSystem, 'updated');
        return true;
      }
      if (verb === 'remove' || verb === 'rm' || verb === 'delete') {
        if (!name) {
          ctx.pushSystem(tr(`Usage: /mcp ${verb} <name>`, `用法：/mcp ${verb} <name>`));
          return true;
        }
        void backendFetch(`${base}/${encodeURIComponent(name)}`, { method: 'DELETE' })
          .then((response) => {
            if (!response.ok) throw new Error(`HTTP ${response.status}`);
            ctx.pushSystem(tr(`MCP server ${name} removed.`, `已移除 MCP 服务器 ${name}。`));
          })
          .catch((error) => ctx.pushSystem(tr(`MCP remove failed for ${name}: ${requestError(error)}`, `移除 MCP 服务器 ${name} 失败：${requestError(error)}`)));
        return true;
      }
      ctx.pushSystem(tr('Usage: /mcp [list|show|connect|add|edit|remove|restart|enable|disable|signin|finish|cancel] [name]', '用法：/mcp [list|show|connect|add|edit|remove|restart|enable|disable|signin|finish|cancel] [name]'));
      return true;
    }

    case 'terminal-setup': {
      // Runs the CLI in this terminal's environment: the worker cannot tell
      // which terminal the TUI is in. Without "apply" it only lists changes.
      const python = process.env.OPENPROGRAM_CLI_PYTHON;
      if (!python) {
        ctx.pushSystem(tr('Run `openprogram terminal-setup` in this terminal.', '请在此终端运行 `openprogram terminal-setup`。'));
        return true;
      }
      const cliArgs = ['-m', 'openprogram', 'terminal-setup'];
      const named = args.filter((word) => word !== 'apply' && word !== '--apply');
      if (args.length !== named.length) cliArgs.push('--apply');
      if (named[0]) cliArgs.push('--terminal', named[0]);
      execFile(python, cliArgs, { timeout: 30_000 }, (error, stdout, stderr) => {
        const text = `${stdout}${stderr}`.trim()
          .replace(/`openprogram terminal-setup --apply( --terminal (\S+))?`/, (_m, _g, name) => `/terminal-setup apply${name ? ` ${name}` : ''}`);
        ctx.pushSystem(text || (error ? tr(`/terminal-setup failed: ${error.message}`, `/terminal-setup 失败：${error.message}`) : ''));
      });
      return true;
    }

    case 'copy': {
      const text = ctx.lastAssistantText?.();
      if (!text) {
        ctx.pushSystem(tr('Nothing to copy yet.', '还没有可复制的内容。'));
        return true;
      }
      ctx.copyToClipboard?.(text)
        .then((ok) => {
          ctx.pushSystem(ok ? tr('Copied last assistant reply to clipboard.', '已将最近一条回复复制到剪贴板。') : tr('Clipboard backend not found.', '未找到剪贴板程序。'));
        })
        .catch((e) => {
          ctx.pushSystem(tr(`Copy failed: ${(e as Error).message}`, `复制失败：${(e as Error).message}`));
        });
      return true;
    }

    default:
      // Unknown slash command: treat as chat. Server may reject or the LLM
      // may handle it. We still forward so the user can see what happened.
      return false;
  }
}

/** /context as text: the same five categories as the Web context panel
 *  (apps/web/components/chat/badges/context-breakdown-panel.tsx). */
/** Structured read-only code-review prompt aligned with openprogram/runtime/commands/workflow_prompts.py. */
export function reviewPrompt(rawArgs = ''): string {
  const target = rawArgs.trim().replace(/\s+/g, ' ');
  if (!target) {
    return `Review the current working-tree code changes. Inspect the diff (\`git status\`, \`git diff\`, and \`git diff --cached\`, plus relevant untracked files; diff against the base branch when the working tree is clean), then read the surrounding code each change depends on.\n\nFocus on correctness, regressions, edge cases, security, and missing tests. Report findings first, most severe first, with concrete file and line references, the impact, and the fix. Leave out style nitpicks and issues the change did not touch. Say plainly when you find nothing; do not modify files.`;
  }
  const lowered = target.toLowerCase();
  if (lowered === 'staged' || lowered === '--staged' || lowered === '--cached') {
    return `Review the current staged code changes. Inspect the staged diff (\`git diff --cached\` and \`git status\`), then read the surrounding code each change depends on.\n\nFocus on correctness, regressions, edge cases, security, and missing tests. Report findings first, most severe first, with concrete file and line references, the impact, and the fix. Leave out style nitpicks and issues the change did not touch. Say plainly when you find nothing; do not modify files.`;
  }
  if (lowered === 'unstaged' || lowered === '--unstaged') {
    return `Review the current unstaged working-tree code changes. Inspect the unstaged diff (\`git diff\` and \`git status\`), then read the surrounding code each change depends on.\n\nFocus on correctness, regressions, edge cases, security, and missing tests. Report findings first, most severe first, with concrete file and line references, the impact, and the fix. Leave out style nitpicks and issues the change did not touch. Say plainly when you find nothing; do not modify files.`;
  }
  return `Review the current code changes against ${target}. Inspect the relevant diff (e.g. \`git diff ${target}...HEAD\` or \`git diff ${target}\` when \`${target}\` is a branch or ref, or the matching paths/scope in the working tree), then read the surrounding code each change depends on.\n\nFocus on correctness, regressions, edge cases, security, and missing tests. Report findings first, most severe first, with concrete file and line references, the impact, and the fix. Leave out style nitpicks and issues the change did not touch. Say plainly when you find nothing; do not modify files.`;
}

/** What /init asks the agent to do, as Claude Code's and Codex's /init ask
 *  theirs: read the project and write the AGENTS.md every turn reads. */
export const INIT_PROMPT = [
  'Write the AGENTS.md for this project, the instructions file OpenProgram reads every turn in this folder.',
  'First read the project: its README, build and package files, CI configuration, the layout of the source and tests, and any CLAUDE.md, .cursorrules or similar instruction files already here.',
  'Then write AGENTS.md at the project root, short and specific to this project: the commands to build, test, lint and run it (a single test too); the layout and where things belong; conventions a newcomer would get wrong; and anything the existing instruction files say that still holds.',
  'Leave out generic advice and anything easy to see from the file list.',
  'If AGENTS.md already exists, improve it in place: keep what is still true, fix what is wrong, add what is missing.',
].join(' ');

export function contextBreakdownText(d: Record<string, any>): string {
  const n = (key: string) => Math.max(0, Number(d[key]) || 0);
  const rows: [string, number][] = [
    [tr('System prompt', '系统提示词'), n('system_prompt') + n('skills')],
    [tr('Tools', '工具'), n('tools_schema') + n('tools_deferred_catalog') + n('mcp_tools') + n('mcp_tools_deferred')],
    [tr('Memory', '记忆'), n('memory')],
    [tr('Conversation', '对话'), n('messages')],
    [tr('Unclassified', '未分类'), n('unclassified')],
  ];
  const used = n('total_used') || rows.reduce((sum, [, tokens]) => sum + tokens, 0);
  const window = n('window') || n('context_window');
  const fmt = (tokens: number) => countText(tr, tokens);
  const share = (tokens: number) => (window ? ` ${((tokens / window) * 100).toFixed(1)}%` : '');
  const miniBar = (tokens: number) => {
    if (!window) return '';
    const filled = Math.max(0, Math.min(10, Math.round((tokens / window) * 10)));
    return `  ${'█'.repeat(filled)}${'░'.repeat(10 - filled)}`;
  };
  const width = Math.max(...rows.map(([label]) => stringWidth(label)));
  const head = window
    ? tr(`Context: ${fmt(used)} of ${fmt(window)} tokens${share(used)}${d.model ? ` · ${d.model}` : ''}`, `上下文：${fmt(used)}/${fmt(window)} 个 token${share(used)}${d.model ? ` · ${d.model}` : ''}`)
    : tr(`Context: ${fmt(used)} tokens${d.model ? ` · ${d.model}` : ''}`, `上下文：${fmt(used)} 个 token${d.model ? ` · ${d.model}` : ''}`);

  const out: string[] = [head];
  if (window > 0) {
    const segWidth = 32;
    const glyphs = ['█', '▓', '▒', '▪', '·'];
    let bar = '';
    rows.forEach(([, tokens], idx) => {
      if (tokens <= 0) return;
      const cells = Math.max(1, Math.round((tokens / window) * segWidth));
      const room = Math.max(0, segWidth - bar.length);
      bar += glyphs[idx % glyphs.length]!.repeat(Math.min(room, cells));
    });
    if (bar.length < segWidth) bar += '░'.repeat(segWidth - bar.length);
    out.push(`  [${bar}]`);
  }

  for (const [label, tokens] of rows) {
    if (tokens <= 0) continue;
    out.push(`  ${padCells(label, width)}  ${fmt(tokens).padStart(9)}${share(tokens)}${miniBar(tokens)}`);
  }
  return out.join('\n');
}
