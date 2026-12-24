import { backendBase, backendFetch } from '../utils/backend.js';

export interface SlashCommand {
  name: string;
  description: string;
  /** Registry layer for backend-sourced commands ("skill" | "user" | ...);
   *  unset for TUI-local commands. */
  source?: string;
}

/** TUI-local actions — each has a handler in handler.ts / REPL.tsx.
 *  Everything else (skill / user / project / plugin / mcp commands)
 *  comes from the worker's unified registry via loadBackendCommands. */
export const SLASH_COMMANDS: SlashCommand[] = [
  { name: 'help', description: 'Show available commands' },
  { name: 'keybindings', description: 'Show and change keyboard shortcuts; set|add|remove|reset ACTION edits the file' },
  { name: 'agents', description: 'List or switch agents' },
  { name: 'agent', description: 'Switch to a different agent' },
  { name: 'harness', description: 'List or switch the session execution harness (openprogram, codex, claude-code, opencode, ...); /harness check <id> asks whether an agent is signed in, /harness import <id> brings in the conversations it keeps' },
  { name: 'project', description: 'List projects or move the active session to another project' },
  { name: 'btw', description: 'Ask a side question about the conversation, also while a turn runs (/btw what did you change?)' },
  { name: 'private', description: 'Start a private chat: kept nowhere, deleted when you leave it' },
  { name: 'continue', description: 'Go on after a usage limit; /continue cancel stops the automatic continuation' },
  { name: 'running', description: 'Show background commands and MCP calls, their output, and stop them' },
  { name: 'rewind', description: 'Go back to an earlier message, with or without the files, or undo that' },
  { name: 'preview', description: 'Start, open or stop the web preview of this project' },
  { name: 'pr', description: 'Pull requests: checks, review comments, automatic repair, merge (/pr 12)' },
  { name: 'model', description: 'Change the model (/model auto: one is picked for each message)' },
  { name: 'models', description: 'List enabled models (or /models pick)' },
  { name: 'fetch-models', description: 'Auto-discover models from a provider (e.g. /fetch-models anthropic)' },
  { name: 'effort', description: 'Set thinking effort (off/minimal/low/medium/high/xhigh)' },
  { name: 'permissions', description: 'Set permission mode (bypass/auto/manual/plan); shift+tab cycles' },
  { name: 'session', description: 'Show current session info' },
  { name: 'sessions', description: 'List sessions' },
  { name: 'branch', description: 'Switch, rename, or delete a conversation branch' },
  { name: 'branches', description: 'List, checkout, rename, or delete conversation branches' },
  { name: 'worktree', description: 'List, keep, discard, or merge isolated git worktrees' },
  { name: 'goal', description: '/goal set <objective> starts a Goal. /goal help lists controls and budgets' },
  { name: 'rename', description: 'Rename the active conversation' },
  { name: 'delete', description: 'Delete the active (or named) conversation' },
  { name: 'jobs', description: 'Show canonical resource state for background jobs' },
  { name: 'scheduler', description: 'List, enable, or disable scheduled tasks' },
  { name: 'gateway', description: 'Inspect model gateway statusline and quotas' },
  { name: 'remote-access', description: 'Inspect or toggle LAN and Anywhere remote access' },
  { name: 'redaction', description: 'Show the secrets hidden from the model provider; show ID once|project|always, hide ID' },
  { name: 'voice', description: 'Show the speech recognition engine and the service that reads replies aloud' },
  { name: 'usage', description: 'Show token usage and billed vs included cost summary' },
  { name: 'machines', description: 'List or manage remote machines' },
  { name: 'attended', description: 'Mark the active session as attended' },
  { name: 'unattended', description: 'Mark the active session as unattended' },
  { name: 'aliases', description: 'List channel-to-session routing aliases' },
  { name: 'web', description: 'Show local Web UI status' },
  { name: 'steer', description: 'Apply an instruction to the current execution at its next safe point' },
  { name: 'fork', description: 'Create an execution branch from a checkpoint and revision manifest' },
  { name: 'retry', description: 'Create a same-revision execution retry from a checkpoint' },
  { name: 'new', description: 'Start a new session' },
  { name: 'resume', description: 'Resume a previous session' },
  { name: 'search', description: 'Search across past sessions' },
  { name: 'clear', description: 'Clear the screen' },
  { name: 'compact', description: 'Compact the conversation' },
  { name: 'context', description: 'Show context token distribution' },
  { name: 'sandbox', description: 'Toggle system sandbox (restrict bash to cwd writes only)' },
  { name: 'config', description: 'Open configuration' },
  { name: 'login', description: 'Manage Claude accounts (add / switch / rename); /login <channel> for chat channels' },
  { name: 'logout', description: 'Open the Claude account panel to deactivate or remove an account' },
  { name: 'memory', description: 'View or edit memory' },
  { name: 'mcp', description: 'Manage MCP servers; /mcp connect signs in to a service' },
  { name: 'import', description: 'Bring over the setup of Claude Code, Codex, Cursor and others; /import undo takes it back' },
  { name: 'backup', description: 'Make, restore or delete a backup' },
  { name: 'cost', description: 'Show token + cost usage' },
  { name: 'export', description: 'Export the current transcript to a file' },
  { name: 'doctor', description: 'Run health diagnostics' },
  { name: 'review', description: 'Review the diff' },
  { name: 'diff', description: 'Show git working-tree diff' },
  { name: 'init', description: "Have the agent read this project and write its AGENTS.md" },
  { name: 'channel', description: 'Connect this conversation to a chat channel (wechat/telegram/...)' },
  { name: 'attach', description: 'Attach a channel peer to this session' },
  { name: 'detach', description: 'Detach a channel peer' },
  { name: 'connections', description: 'List channel bindings' },
  { name: 'copy', description: 'Copy the last assistant reply' },
  { name: 'bell', description: 'Toggle terminal-bell on long turns' },
  { name: 'terminal-setup', description: 'Set up this terminal so Shift+Enter adds a new line (apply to make the changes)' },
  { name: 'theme', description: 'Switch the color theme (dark / light / dim)' },
  { name: 'style', description: 'Show or set the output style (how replies are written)' },
  { name: 'welcome', description: 'Re-show the welcome banner' },
  { name: 'quit', description: 'Exit OpenProgram' },
];

let backendCommands: SlashCommand[] = [];
let lastLoad = 0;

/** Fetch the unified command registry (skill / user / project / plugin /
 *  mcp layers) from the worker's /api/commands and cache it for
 *  completion + help. TUI-local names win on collision. The commands and
 *  trusted skills of a project come only for a conversation of that project,
 *  so call it again when the conversation changes; the last call decides, and
 *  a fetch failure keeps the previous snapshot. */
export async function loadBackendCommands(sessionId?: string): Promise<void> {
  const load = ++lastLoad;
  try {
    const query = sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : '';
    const r = await backendFetch(`${backendBase()}/api/commands${query}`);
    if (!r.ok) return;
    const d = (await r.json()) as { commands?: Array<Record<string, unknown>> };
    if (load !== lastLoad) return;
    const locals = new Set(SLASH_COMMANDS.map((c) => c.name));
    backendCommands = (d.commands ?? [])
      .filter((c) => c
        && typeof c.name === 'string'
        && c.user_invocable !== false
        && !c.hidden
        && !locals.has(c.name as string))
      .map((c) => ({
        name: c.name as string,
        description: (c.description as string) || `${(c.source_label as string) || (c.source as string)} command`,
        source: c.source as string,
      }));
  } catch {
    /* worker unreachable — local commands still work */
  }
}

/** TUI-local commands + backend registry commands, for completion,
 *  the ctrl+K palette, and /help. */
export const allSlashCommands = (): SlashCommand[] =>
  [...SLASH_COMMANDS, ...backendCommands];

export const findBackendCommand = (name: string): SlashCommand | undefined =>
  backendCommands.find((c) => c.name === name);

export interface InvokeResult {
  ok: boolean;
  kind: string;
  rendered: string;
  error?: string;
}

/** Resolve + render a registry command via POST /api/commands/invoke.
 *  Returns null when the worker is unreachable. */
export async function invokeBackendCommand(
  text: string,
  sessionId?: string,
): Promise<InvokeResult | null> {
  try {
    const r = await backendFetch(`${backendBase()}/api/commands/invoke`, {
      method: 'POST',
      signal: AbortSignal.timeout(20_000),
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text, session_id: sessionId ?? '' }),
    });
    if (!r.ok) return null;
    return (await r.json()) as InvokeResult;
  } catch {
    return null;
  }
}
