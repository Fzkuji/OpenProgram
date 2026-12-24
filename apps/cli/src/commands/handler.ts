import { execFile } from 'child_process';
import { homedir } from 'node:os';
import { resolve } from 'node:path';
import { BackendClient } from '../ws/client.js';
import type { ForkPayload, RetryPayload, SteerPayload } from '../ws/wire.generated.js';
import type { PermissionMode, PickerKind, ThinkingEffort } from '../screens/repl/types.js';
import { allSlashCommands } from './registry.js';
import { askWorker } from './controlRequests.js';
import { cancelSignIn, connectServer, serverLine, serverText, signInAgain, type McpServer } from './mcpConnect.js';
import { backendBase, backendFetch, openInBrowser, webUiUrls } from '../utils/backend.js';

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
  /** Set the thinking budget for subsequent chat turns. */
  setThinkingEffort?: (effort: ThinkingEffort) => void;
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
  const lines = ['Available commands:'];
  for (const c of allSlashCommands()) {
    const tag = c.source ? ` [${c.source}]` : '';
    lines.push(`  /${c.name.padEnd(14)} ${c.description}${tag}`);
  }
  return lines.join('\n');
};

const attachUsage = (
  'Usage: /attach <channel> <account> <peer>\n' +
  '  channel : wechat | telegram | discord | slack\n' +
  '  account : the account_id you registered (e.g. "default", "work")\n' +
  '  peer    : the channel-side user/chat id (wxid_xxx, chat_id, …)\n' +
  '\n' +
  'After attach, that peer\'s inbound messages route into the current\n' +
  'session instead of the agent.session_scope default.'
);

const detachUsage = (
  'Usage: /detach <channel> <account> <peer>'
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
  return { error: `'${wanted}' is no project here. /project lists them.` };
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

const THINKING_EFFORTS: ThinkingEffort[] = ['off', 'minimal', 'low', 'medium', 'high', 'xhigh'];

const normalizeThinkingEffort = (raw: string): ThinkingEffort | null => {
  const v = raw.toLowerCase();
  if (v === 'min') return 'minimal';
  if (v === 'med') return 'medium';
  if (v === 'xhi' || v === 'x-high' || v === 'extra-high') return 'xhigh';
  if ((THINKING_EFFORTS as string[]).includes(v)) return v as ThinkingEffort;
  return null;
};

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
function refreshConversations(client: SlashContext['client']): void {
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
      ctx.pushSystem('Started a new session.');
      return true;
    }

    case 'steer': {
      const message = args.join(' ').trim();
      if (!message) {
        ctx.pushSystem('Usage: /steer <instruction>');
      } else if (!ctx.submitExecutionCommand?.('steer', { message })) {
        ctx.pushSystem('Steer unavailable: no current execution version.');
      }
      return true;
    }

    case 'retry': {
      const checkpoint_id = args[0];
      if (!ctx.submitExecutionCommand?.('retry', checkpoint_id ? { checkpoint_id } : {})) {
        ctx.pushSystem('Retry unavailable: no current execution version.');
      }
      return true;
    }

    case 'fork': {
      if (args.length !== 3) {
        ctx.pushSystem('Usage: /fork <checkpoint-id> <manifest-id> <proof-hash>');
        return true;
      }
      if (!ctx.submitExecutionCommand?.('fork', {
        checkpoint_id: args[0]!, manifest_id: args[1]!, proof_hash: args[2]!,
      })) {
        ctx.pushSystem('Fork unavailable: no current execution version.');
      }
      return true;
    }

    case 'attended':
    case 'unattended': {
      // Toggle whether the agent may ask you questions on this session.
      const conv = ctx.currentConversation;
      if (!conv) { ctx.pushSystem('No active session.'); return true; }
      const on = cmd === 'attended'
        ? (args[0] !== 'off')   // /attended [on|off], default on
        : false;                // /unattended
      ctx.client.send({ action: 'set_attended', session_id: conv, attended: on });
      return true;
    }

    case 'session': {
      const lines = [
        `agent          : ${ctx.currentAgent ?? '—'}`,
        `model          : ${ctx.currentModel ?? '—'}`,
        `conversation   : ${ctx.currentConversation ?? '(new)'}`,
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
        if (!conv) { ctx.pushSystem('No active session.'); return true; }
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
      ctx.pushSystem('Listing agents… (see sidebar update once received)');
      return true;
    }

    case 'connections': {
      // slash commands run silently — no user echo
      ctx.client.send({ action: 'list_channel_bindings' });
      ctx.pushSystem('Listing channel bindings…');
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
      ctx.pushSystem(`Requested ${cmd}.`);
      return true;
    }

    case 'attach': {
      // slash commands run silently — no user echo
      if (args.length < 3) {
        ctx.pushSystem(attachUsage);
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
          ? `Attached ${channel}:${account_id}:${peer} → ${ctx.currentConversation}`
          : `Attached ${channel}:${account_id}:${peer}. Open a chat or wait for ` +
            `inbound — the session will materialize on first message.`,
      );
      return true;
    }

    case 'detach': {
      // slash commands run silently — no user echo
      if (args.length < 3) {
        ctx.pushSystem(detachUsage);
        return true;
      }
      const [channel, account_id, peer] = args as [string, string, string];
      ctx.client.send({ action: 'detach_session', channel, account_id, peer });
      ctx.pushSystem(`Detached ${channel}:${account_id}:${peer}`);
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
      ctx.pushSystem(`Set default agent → ${id}`);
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
        ctx.pushSystem('Usage: /fetch-models <provider>  (e.g. anthropic, google, openai)');
        return true;
      }
      const provider = args[0]!;
      const base = backendBase();
      ctx.pushSystem(`Fetching models for ${provider}...`);
      void backendFetch(`${base}/api/providers/${encodeURIComponent(provider)}/fetch-models`, {
        method: 'POST',
      })
        .then((r) => r.json())
        .then((d: any) => {
          if (d?.error) {
            ctx.pushSystem(`Fetch failed: ${d.error}`);
          } else {
            ctx.pushSystem(
              `${provider}: fetched ${d.fetched} models, added ${d.added} new ` +
              `(total custom: ${d.total_custom})`,
            );
          }
        })
        .catch((e) => ctx.pushSystem(`Fetch error: ${e}`));
      return true;
    }

    case 'effort': {
      if (!ctx.setThinkingEffort) {
        ctx.pushSystem('/effort is not available in this screen.');
        return true;
      }
      if (args.length < 1) {
        ctx.openPicker('effort');
        return true;
      }
      const effort = normalizeThinkingEffort(args[0]!);
      if (!effort) {
        ctx.pushSystem(`Unknown effort '${args[0]}'. Use one of: ${THINKING_EFFORTS.join(', ')}`);
        return true;
      }
      ctx.setThinkingEffort(effort);
      ctx.pushSystem(`Thinking effort set to ${effort}.`);
      return true;
    }

    case 'permissions': {
      if (!ctx.setPermissionMode) {
        ctx.pushSystem('/permissions is not available in this screen.');
        return true;
      }
      if (args.length < 1) {
        ctx.openPicker('permission');
        return true;
      }
      const mode = normalizePermissionMode(args[0]!);
      if (!mode) {
        ctx.pushSystem(`Unknown permission mode '${args[0]}'. Use one of: ${PERMISSION_MODE_NAMES.join(', ')}`);
        return true;
      }
      ctx.setPermissionMode(mode);
      ctx.pushSystem(`Permission mode change requested: ${mode}.`);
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
      ctx.pushSystem(`Searching for "${query}"…`);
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
          ctx.pushSystem('Usage: /channel rm <channel> <account_id>');
          return true;
        }
        const [, channel, account_id] = args as [string, string, string];
        ctx.client.send({
          action: 'remove_channel_account',
          channel,
          account_id,
        } as never);
        ctx.pushSystem(`Removing ${channel}:${account_id}...`);
        return true;
      }
      // No-arg: multi-step picker → channel → account → bind action.
      ctx.client.send({ action: 'list_channel_accounts' });
      ctx.openPicker('channel');
      return true;
    }

    case 'bell': {
      const on = ctx.toggleBell();
      ctx.pushSystem(`Terminal bell on long turns: ${on ? 'on' : 'off'}`);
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
          ? `Theme set to ${name}.`
          : `Unknown theme '${name}'. Try /theme to pick from a list.`,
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
        if (!row) throw new Error('agent.output_style is not available on this server');
        return { value: String(row.value ?? 'default'), choices: row.choices ?? [] };
      };
      if (args.length < 1) {
        void readStyle()
          .then(({ value, choices }) => {
            const names = choices.length ? choices : [value];
            ctx.pushSystem(
              `Output style (how replies are written):\n${names
                .map((n) => `${n === value ? '●' : '○'} ${n}`)
                .join('\n')}\n\nSwitch with /style <name>.`,
            );
          })
          .catch((error) => ctx.pushSystem(`Style list failed: ${requestError(error)}`));
        return true;
      }
      const wanted = args[0]!;
      void readStyle()
        .then(async ({ choices }) => {
          if (choices.length && !choices.includes(wanted)) {
            ctx.pushSystem(
              `Unknown style '${wanted}'. Available: ${choices.join(', ')}`,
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
              ? 'Output style set to default (no extra guidance).'
              : `Output style set to ${wanted}. Applies from the next turn.`,
          );
        })
        .catch((error) => ctx.pushSystem(`Style change failed: ${requestError(error)}`));
      return true;
    }

    case 'welcome': {
      ctx.showWelcome();
      return true;
    }

    case 'export': {
      ctx.exportTranscript(args[0]).then(
        (path) => ctx.pushSystem(`Exported transcript → ${path}`),
        (e: Error) => ctx.pushSystem(`Export failed: ${e.message}`),
      );
      return true;
    }

    case 'cost': {
      // Token + cost stats live in the BottomBar; surface the latest here.
      ctx.pushSystem(
        'Current token usage is shown on the bottom bar. ↓ input, ↑ output.',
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
          ctx.pushSystem(`Web UI: ${urls.display}`);
        } else {
          ctx.pushSystem('Could not determine the web UI URL — no verified backend endpoint.');
        }
      } catch (e) {
        ctx.pushSystem(`/web failed: ${(e as Error).message}`);
      }
      return true;
    }

    case 'init': {
      if (!ctx.submitChat) {
        ctx.pushSystem('Init is unavailable in this terminal session.');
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
      // Show the working-tree diff. Spawn git, capture stdout, render as
      // a system note. Bounded — too long renders a (+N more) tail.
      try {
        const range = args.join(' ') || '';
        import('child_process').then(({ spawnSync }) => {
          const out = spawnSync('git', range ? ['diff', range] : ['diff'], {
            encoding: 'utf8',
            maxBuffer: 1024 * 1024,
          });
          if (out.status !== 0 && (out.stderr ?? '').trim()) {
            ctx.pushSystem(`git diff: ${out.stderr}`);
            return;
          }
          const text = (out.stdout ?? '').trimEnd();
          if (!text) {
            ctx.pushSystem('No working-tree changes.');
            return;
          }
          const lines = text.split('\n');
          const cap = 400;
          const shown = lines.slice(0, cap).join('\n');
          const tail = lines.length > cap ? `\n… (+${lines.length - cap} more lines)` : '';
          ctx.pushSystem(`${shown}${tail}`);
        });
      } catch (e) {
        ctx.pushSystem(`/diff failed: ${(e as Error).message}`);
      }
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
        ctx.pushSystem('No conversation yet: the context is empty.');
        return true;
      }
      void backendFetch(`${backendBase()}/api/sessions/${encodeURIComponent(conv)}/context`)
        .then(async (response) => {
          const data = await response.json().catch(() => ({})) as Record<string, any>;
          if (!response.ok || data.error) throw new Error(data.error ?? data.detail ?? `HTTP ${response.status}`);
          ctx.pushSystem(contextBreakdownText(data));
        })
        .catch((error) => ctx.pushSystem(`Context failed: ${requestError(error)}`));
      return true;
    }

    case 'review': {
      if (!ctx.submitChat) {
        ctx.pushSystem('Review is unavailable in this terminal session.');
        return true;
      }
      const target = args.join(' ').trim();
      ctx.submitChat(
        target
          ? `Review the current code changes against ${target}. Focus on correctness, regressions, security, and missing tests. Report findings first with file and line references; do not modify files.`
          : 'Review the current working-tree changes. Focus on correctness, regressions, security, and missing tests. Report findings first with file and line references; do not modify files.',
      );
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
          .catch((error) => ctx.pushSystem(`${label} failed: ${requestError(error)}`));
      };
      if (verb === 'status') {
        report('Memory status', backendFetch(`${base}/status`), (data) =>
          `Memory status\n${JSON.stringify(data, null, 2)}`);
        return true;
      }
      if (verb === 'list') {
        report('Memory list', backendFetch(`${base}/topics`), (data) => {
          const topics = Array.isArray(data) ? data : [];
          return topics.length
            ? `Memory topics:\n${topics.map((topic) => `• ${topic.path}${topic.title ? ` — ${topic.title}` : ''}`).join('\n')}`
            : 'Memory topics: none.';
        });
        return true;
      }
      if (verb === 'recall' || verb === 'search') {
        const query = [path, ...rest].filter(Boolean).join(' ');
        if (!query) {
          ctx.pushSystem('Usage: /memory recall <query>');
          return true;
        }
        report(
          'Memory recall',
          backendFetch(`${base}/refs?q=${encodeURIComponent(query)}&limit=8`),
          (data) => {
            const rows = Array.isArray(data) ? data : [];
            return rows.length
              ? rows.map((row) => `--- topics/${row.topic_path}#^${row.memory_id}\n${row.content}`).join('\n\n')
              : `No memories matched ${JSON.stringify(query)}.`;
          },
        );
        return true;
      }
      if (verb === 'show') {
        if (!path) {
          ctx.pushSystem('Usage: /memory show <topic-path|core>');
          return true;
        }
        const url = path === 'core'
          ? `${base}/core`
          : `${base}/topics/${encodeURIComponent(path)}`;
        report('Memory show', backendFetch(url), (data) =>
          `Memory ${path}\n\n${String(data.content ?? '')}`);
        return true;
      }
      if (verb === 'edit' || verb === 'set') {
        const content = rest.join(' ');
        if (!path || !content) {
          ctx.pushSystem('Usage: /memory edit <topic-path|core> <content> (quote content with spaces; use alt+enter for newlines)');
          return true;
        }
        const url = path === 'core'
          ? `${base}/core`
          : `${base}/topics/${encodeURIComponent(path)}`;
        report(
          'Memory edit',
          backendFetch(url, {
            method: 'PUT',
            headers: { 'content-type': 'application/json' },
            body: JSON.stringify({ content }),
          }),
          (data) => `Memory ${path} saved.${data.warning ? `\nWarning: ${data.warning}` : ''}`,
        );
        return true;
      }
      ctx.pushSystem('Usage: /memory [status|list|recall|show|edit]');
      return true;
    }

    case 'compact': {
      const session_id = ctx.currentConversation;
      if (!session_id) {
        ctx.pushSystem('No active session to compact.');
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
            `Doctor report\n\n${results.join('\n')}\n\n${data.all_ok ? 'All checks passed.' : 'Some checks failed.'}`,
          );
        })
        .catch((error) => ctx.pushSystem(`Doctor check failed: ${requestError(error)}`));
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
              ? `MCP servers:\n${servers.map(serverLine).join('\n')}`
              : 'MCP servers: none configured. /mcp connect lists services to connect.');
          })
          .catch((error) => ctx.pushSystem(`MCP list failed: ${requestError(error)}`));
        return true;
      }
      if (verb === 'show') {
        if (!name) {
          ctx.pushSystem('Usage: /mcp show <name>');
          return true;
        }
        void backendFetch(`${base}/${encodeURIComponent(name)}`)
          .then(async (response) => {
            if (!response.ok) throw new Error(`HTTP ${response.status}`);
            ctx.pushSystem(serverText(await response.json() as McpServer));
          })
          .catch((error) => ctx.pushSystem(`MCP show failed: ${requestError(error)}`));
        return true;
      }
      if (verb === 'restart' || verb === 'enable' || verb === 'disable') {
        if (!name) {
          ctx.pushSystem(`Usage: /mcp ${verb} <name>`);
          return true;
        }
        if (verb !== 'disable') {
          const done = verb === 'restart' ? 'restarted' : 'enabled';
          void connectServer(name, { path: `/api/mcp/servers/${encodeURIComponent(name)}/${verb}`, method: 'POST' }, ctx.pushSystem, done);
          return true;
        }
        void backendFetch(`${base}/${encodeURIComponent(name)}/${verb}`, { method: 'POST' })
          .then((response) => {
            if (!response.ok) throw new Error(`HTTP ${response.status}`);
            ctx.pushSystem(`MCP server ${name} ${verb}d.`);
          })
          .catch((error) => ctx.pushSystem(`MCP ${verb} failed for ${name}: ${requestError(error)}`));
        return true;
      }
      if (verb === 'cancel') {
        if (name) void cancelSignIn(name, ctx.pushSystem);
        else ctx.pushSystem('Usage: /mcp cancel <name>  (stop waiting for a sign-in)');
        return true;
      }
      if (verb === 'signin') {
        if (name) void signInAgain(name, ctx.pushSystem);
        else ctx.pushSystem('Usage: /mcp signin <name>  (sign in again, also with another account)');
        return true;
      }
      if (verb === 'add') {
        if (!name) {
          ctx.pushSystem('Usage: /mcp add <name> <command> [args…] [--env KEY=VALUE] [--timeout N] [--disabled]\n'
            + '       /mcp add <name> <https://address> [--bearer TOKEN] [--disabled]   a remote server; without a token it signs in in the browser');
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
              ctx.pushSystem(`Invalid --env value: ${item}. Expected KEY=VALUE.`);
              return true;
            }
            env[item.slice(0, split)] = item.slice(split + 1);
          } else {
            command.push(value);
          }
        }
        if (!command.length || !Number.isFinite(timeout) || timeout <= 0) {
          ctx.pushSystem('MCP add requires a command and a positive --timeout.');
          return true;
        }
        const isRemote = isAddress(command[0]);
        if (isRemote && command.length > 1) {
          ctx.pushSystem(`Not added: nothing but options follows an address, and here ${command.slice(1).join(' ')} does.`);
          return true;
        }
        if (token && !isRemote) {
          ctx.pushSystem('Not added: --bearer is for an address. Write an option of the command after the command.');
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
          ctx.pushSystem('Usage: /mcp edit <name> <command|timeout|tool-timeout|enabled|keep-running|idle-minutes|url|env|project|cwd> <value…>\n'
            + 'project takes a name or a folder, or `all`; cwd, tool-timeout and idle-minutes take `default` too.');
          return true;
        }
        let body: Record<string, unknown> | null = null;
        if (field === 'project') {
          void projectNamed(ctx.client, values.join(' ')).then((project) => {
            if ('error' in project) ctx.pushSystem(`MCP edit failed for ${name}: ${project.error}`);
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
          ctx.pushSystem(`Invalid MCP edit field/value: ${field} ${values.join(' ')}`);
          return true;
        }
        void connectServer(name, { path: `/api/mcp/servers/${encodeURIComponent(name)}`, method: 'PATCH', body }, ctx.pushSystem, 'updated');
        return true;
      }
      if (verb === 'remove' || verb === 'rm' || verb === 'delete') {
        if (!name) {
          ctx.pushSystem(`Usage: /mcp ${verb} <name>`);
          return true;
        }
        void backendFetch(`${base}/${encodeURIComponent(name)}`, { method: 'DELETE' })
          .then((response) => {
            if (!response.ok) throw new Error(`HTTP ${response.status}`);
            ctx.pushSystem(`MCP server ${name} removed.`);
          })
          .catch((error) => ctx.pushSystem(`MCP remove failed for ${name}: ${requestError(error)}`));
        return true;
      }
      ctx.pushSystem('Usage: /mcp [list|show|connect|add|edit|remove|restart|enable|disable|signin|finish|cancel] [name]');
      return true;
    }

    case 'terminal-setup': {
      // Runs the CLI in this terminal's environment: the worker cannot tell
      // which terminal the TUI is in. Without "apply" it only lists changes.
      const python = process.env.OPENPROGRAM_CLI_PYTHON;
      if (!python) {
        ctx.pushSystem('Run `openprogram terminal-setup` in this terminal.');
        return true;
      }
      const cliArgs = ['-m', 'openprogram', 'terminal-setup'];
      const named = args.filter((word) => word !== 'apply' && word !== '--apply');
      if (args.length !== named.length) cliArgs.push('--apply');
      if (named[0]) cliArgs.push('--terminal', named[0]);
      execFile(python, cliArgs, { timeout: 30_000 }, (error, stdout, stderr) => {
        const text = `${stdout}${stderr}`.trim()
          .replace(/`openprogram terminal-setup --apply( --terminal (\S+))?`/, (_m, _g, name) => `/terminal-setup apply${name ? ` ${name}` : ''}`);
        ctx.pushSystem(text || (error ? `/terminal-setup failed: ${error.message}` : ''));
      });
      return true;
    }

    case 'copy': {
      const text = ctx.lastAssistantText?.();
      if (!text) {
        ctx.pushSystem('Nothing to copy yet.');
        return true;
      }
      ctx.copyToClipboard?.(text)
        .then((ok) => {
          ctx.pushSystem(ok ? 'Copied last assistant reply to clipboard.' : 'Clipboard backend not found.');
        })
        .catch((e) => {
          ctx.pushSystem(`Copy failed: ${(e as Error).message}`);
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
    ['System prompt', n('system_prompt') + n('skills')],
    ['Tools', n('tools_schema') + n('tools_deferred_catalog') + n('mcp_tools') + n('mcp_tools_deferred')],
    ['Memory', n('memory')],
    ['Conversation', n('messages')],
    ['Unclassified', n('unclassified')],
  ];
  const used = n('total_used') || rows.reduce((sum, [, tokens]) => sum + tokens, 0);
  const window = n('window') || n('context_window');
  const fmt = (tokens: number) => tokens.toLocaleString('en-US');
  const share = (tokens: number) => (window ? ` ${((tokens / window) * 100).toFixed(1)}%` : '');
  const miniBar = (tokens: number) => {
    if (!window) return '';
    const filled = Math.max(0, Math.min(10, Math.round((tokens / window) * 10)));
    return `  ${'█'.repeat(filled)}${'░'.repeat(10 - filled)}`;
  };
  const width = Math.max(...rows.map(([label]) => label.length));
  const head = window
    ? `Context: ${fmt(used)} of ${fmt(window)} tokens${share(used)}${d.model ? ` · ${d.model}` : ''}`
    : `Context: ${fmt(used)} tokens${d.model ? ` · ${d.model}` : ''}`;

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
    out.push(`  ${label.padEnd(width)}  ${fmt(tokens).padStart(9)}${share(tokens)}${miniBar(tokens)}`);
  }
  return out.join('\n');
}
