import { backendBase, backendFetch } from '../utils/backend.js';
import { tr } from '../i18n.js';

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
  { name: 'help', get description() { return tr('Show available commands', '显示可用命令'); } },
  { name: 'keybindings', get description() { return tr('Show and change keyboard shortcuts; set|add|remove|reset ACTION edits the file', '查看和更改键盘快捷键；set|add|remove|reset ACTION 会修改文件'); } },
  { name: 'agents', get description() { return tr('List or switch agents', '列出或切换 Agent'); } },
  { name: 'agent', get description() { return tr('Switch to a different agent', '切换到另一个 Agent'); } },
  { name: 'harness', get description() { return tr('List or switch the session execution harness (openprogram, codex, claude-code, opencode, ...); /harness check <id> asks whether an agent is signed in, /harness import <id> brings in the conversations it keeps', '列出或切换对话的执行 harness（openprogram、codex、claude-code、opencode 等）；/harness check <id> 检查 Agent 是否已登录，/harness import <id> 导入它保存的对话'); } },
  { name: 'project', get description() { return tr('List projects or move the active session to another project', '列出项目，或将当前对话移至另一个项目'); } },
  { name: 'btw', get description() { return tr('Ask a side question about the conversation, also while a turn runs (/btw what did you change?)', '就当前对话提一个附带问题，任务运行时也可以（/btw 你改了什么？）'); } },
  { name: 'compare', get description() { return tr('Send the next message to two to four models and go on from one reply; /compare replies, new, off', '将下一条消息发给二到四个模型，并从其中一个回复继续；/compare replies、new、off'); } },
  { name: 'private', get description() { return tr('Start a private chat: kept nowhere, deleted when you leave it', '开始私密对话：不保存任何内容，离开时删除'); } },
  { name: 'continue', get description() { return tr('Go on after a usage limit; /continue cancel stops the automatic continuation', '在用量限制后继续；/continue cancel 停止自动继续'); } },
  { name: 'running', get description() { return tr('Show background commands and MCP calls, their output, and stop them', '显示后台命令和 MCP 调用及其输出，并可停止'); } },
  { name: 'rewind', get description() { return tr('Go back to an earlier message, with or without the files, or undo that', '回到较早的消息，可选择是否恢复文件，也可撤销'); } },
  { name: 'undo', get description() { return tr("Revert the last turn's file edits (/redo reapplies them)", '撤销上一轮的文件修改（/redo 可重新应用）'); } },
  { name: 'redo', get description() { return tr('Reapply file edits reverted by /undo', '重新应用被 /undo 撤销的文件修改'); } },
  { name: 'tree', get description() { return tr('Visualize the conversation DAG tree and switch branches interactively', '查看对话 DAG 分支树并交互式切换分支'); } },
  { name: 'run', get description() { return tr('Run a command of this project: start, test, build, prepare a worktree (/run test)', '运行此项目的命令：启动、测试、构建、准备 worktree（/run test）'); } },
  { name: 'trust', get description() { return tr('Review the files of this folder that instruct the agent or run programs', '检查此文件夹中会指示 Agent 或运行程序的文件'); } },
  { name: 'preview', get description() { return tr('Start, open or stop the web preview of this project', '启动、打开或停止此项目的网页预览'); } },
  { name: 'pr', get description() { return tr('Pull requests, or merge requests on GitLab: checks, review comments, automatic repair, merge (/pr 12)', '拉取请求（GitLab 上为合并请求）：检查、评审意见、自动修复、合并（/pr 12）'); } },
  { name: 'model', get description() { return tr('Change the model (/model auto: one is picked for each message)', '更改模型（/model auto：每条消息自动选择）'); } },
  { name: 'models', get description() { return tr('List enabled models (or /models pick)', '列出已启用的模型（或用 /models pick 选择）'); } },
  { name: 'fetch-models', get description() { return tr('Auto-discover models from a provider (e.g. /fetch-models anthropic)', '从服务商自动获取模型列表（例如 /fetch-models anthropic）'); } },
  { name: 'effort', get description() { return tr('Set thinking effort (off/minimal/low/medium/high/xhigh/max/ultra/persistent)', '设置思考强度（off/minimal/low/medium/high/xhigh/max/ultra/persistent）'); } },
  { name: 'fast', get description() { return tr('Toggle fast mode (priority service tier): /fast [on|off|status]', '切换高速模式（优先服务档位）：/fast [on|off|status]'); } },
  { name: 'permissions', get description() { return tr('Set permission mode (bypass/auto/manual/plan); shift+tab cycles', '设置权限模式（bypass/auto/manual/plan）；shift+tab 循环切换'); } },
  { name: 'session', get description() { return tr('Show current session info', '显示当前对话信息'); } },
  { name: 'sessions', get description() { return tr('List sessions', '列出对话'); } },
  { name: 'branch', get description() { return tr('Switch, rename, or delete a conversation branch', '切换、重命名或删除对话分支'); } },
  { name: 'branches', get description() { return tr('List, checkout, rename, or delete conversation branches', '列出、检出、重命名或删除对话分支'); } },
  { name: 'worktree', get description() { return tr('List, keep, discard, or merge isolated git worktrees', '列出、保留、丢弃或合并独立的 git worktree'); } },
  { name: 'goal', get description() { return tr('/goal set <objective> starts a Goal. /goal help lists controls and budgets', '/goal set <objective> 开始一个目标。/goal help 列出控制命令和预算'); } },
  { name: 'rename', get description() { return tr('Rename the active conversation', '重命名当前对话'); } },
  { name: 'delete', get description() { return tr('Delete the active (or named) conversation', '删除当前（或指定的）对话'); } },
  { name: 'jobs', get description() { return tr('Show canonical resource state for background jobs', '显示后台任务的资源状态'); } },
  { name: 'scheduler', get description() { return tr('List, enable, or disable scheduled tasks; /scheduler run <id> runs one now; /scheduler events|check <id> for one that starts when something happens', '列出、启用或停用定时任务；/scheduler run <id> 立即运行一个；/scheduler events|check <id> 用于由事件启动的任务'); } },
  { name: 'gateway', get description() { return tr('Inspect model gateway statusline and quotas', '查看模型网关的状态和额度'); } },
  { name: 'remote-access', get description() { return tr('Inspect or toggle LAN and Anywhere remote access', '查看或切换局域网和 Anywhere 远程访问'); } },
  { name: 'redaction', get description() { return tr('Show the secrets hidden from the model provider; show ID once|project|always, hide ID', '显示对模型服务商隐藏的机密；show ID once|project|always，hide ID'); } },
  { name: 'voice', get description() { return tr('Show the speech recognition engine and the service that reads replies aloud', '显示语音识别引擎和朗读回复的服务'); } },
  { name: 'usage', get description() { return tr('Show token usage and billed vs included cost summary', '显示 token 用量，以及计费与套餐内费用摘要'); } },
  { name: 'machines', get description() { return tr('List or manage remote machines', '列出或管理远程电脑'); } },
  { name: 'attended', get description() { return tr('Mark the active session as attended', '将当前对话标记为有人值守'); } },
  { name: 'unattended', get description() { return tr('Mark the active session as unattended', '将当前对话标记为无人值守'); } },
  { name: 'aliases', get description() { return tr('List channel-to-session routing aliases', '列出渠道到对话的路由别名'); } },
  { name: 'web', get description() { return tr('Show local Web UI status', '显示本机 Web UI 状态'); } },
  { name: 'steer', get description() { return tr('Apply an instruction to the current execution at its next safe point', '在当前执行的下一个安全点应用一条指示'); } },
  { name: 'fork', get description() { return tr('Fork the current conversation into a new session (/fork [name]); /fork execution <ckpt> <manifest> <proof> for execution branches', '将当前对话分支为新对话（/fork [name]）；/fork execution <ckpt> <manifest> <proof> 用于执行分支'); } },
  { name: 'retry', get description() { return tr('Create a same-revision execution retry from a checkpoint', '从检查点以相同修订重试执行'); } },
  { name: 'new', get description() { return tr('Start a new session', '开始新对话'); } },
  { name: 'resume', get description() { return tr('Resume a previous session', '恢复以前的对话'); } },
  { name: 'search', get description() { return tr('Search across past sessions', '在以往对话中搜索'); } },
  { name: 'clear', get description() { return tr('Clear the screen', '清屏'); } },
  { name: 'compact', get description() { return tr('Compact the conversation', '压缩对话'); } },
  { name: 'context', get description() { return tr('Show context token distribution', '显示上下文的 token 分布'); } },
  { name: 'sandbox', get description() { return tr('Toggle system sandbox (restrict bash to cwd writes only)', '切换系统沙箱（bash 只能写入当前目录）'); } },
  { name: 'config', get description() { return tr('Open configuration', '打开配置'); } },
  { name: 'login', get description() { return tr('Manage Claude accounts (add / switch / rename); /login <channel> for chat channels', '管理 Claude 账号（添加、切换、重命名）；/login <channel> 用于聊天渠道'); } },
  { name: 'logout', get description() { return tr('Open the Claude account panel to deactivate or remove an account', '打开 Claude 账号面板，停用或移除账号'); } },
  { name: 'memory', get description() { return tr('View or edit memory', '查看或编辑记忆'); } },
  { name: 'mcp', get description() { return tr('Manage MCP servers; /mcp connect signs in to a service', '管理 MCP 服务器；/mcp connect 登录服务'); } },
  { name: 'import', get description() { return tr('Bring over the setup of Claude Code, Codex, Cursor and others; /import undo takes it back', '导入 Claude Code、Codex、Cursor 等的配置；/import undo 撤销'); } },
  { name: 'board', get description() { return tr('The tasks of the project: start, stop, accept; /board add <title>, /board plan <goal>', '项目的任务：启动、停止、验收；/board add <title>，/board plan <goal>'); } },
  { name: 'computers', get description() { return tr('Keep the setup the same on your paired computers, see what differs, undo a change', '在已配对的电脑上保持相同配置，查看差异，撤销改动'); } },
  { name: 'continue-on', get description() { return tr('Continue this conversation on another of your computers', '在你的另一台电脑上继续此对话'); } },
  { name: 'backup', get description() { return tr('Make, restore or delete a backup', '创建、恢复或删除备份'); } },
  { name: 'storage', get description() { return tr('Show what uses the disk, clear it, and list the conversations by size', '显示磁盘占用并清理，按大小列出对话'); } },
  { name: 'cost', get description() { return tr('Show token + cost usage', '显示 token 和费用'); } },
  { name: 'share', get description() { return tr('Share this conversation by a link this computer serves, and see or end the links', '用本机提供的链接分享此对话，查看或结束链接'); } },
  { name: 'export', get description() { return tr('Export the conversation to a file: Markdown, or HTML or PDF by the name (/export plan.pdf)', '将对话导出到文件：默认 Markdown，按文件名可为 HTML 或 PDF（/export plan.pdf）'); } },
  { name: 'doctor', get description() { return tr('Run health diagnostics', '运行诊断'); } },
  { name: 'review', get description() { return tr('Review code changes (/review [target|branch|staged])', '审查代码更改（/review [target|branch|staged]）'); } },
  { name: 'diff', get description() { return tr('Show git working-tree diff', '显示 git 工作树差异'); } },
  { name: 'init', get description() { return tr("Have the agent read this project and write its AGENTS.md", '让 Agent 阅读此项目并编写 AGENTS.md'); } },
  { name: 'channel', get description() { return tr('Connect this conversation to a chat channel (wechat/telegram/...)', '将此对话连接到聊天渠道（微信、Telegram 等）'); } },
  { name: 'attach', get description() { return tr('Attach a channel peer to this session', '将渠道对象绑定到此对话'); } },
  { name: 'detach', get description() { return tr('Detach a channel peer', '解除渠道对象的绑定'); } },
  { name: 'connections', get description() { return tr('List channel bindings', '列出渠道绑定'); } },
  { name: 'copy', get description() { return tr('Copy the last assistant reply', '复制最近一条回复'); } },
  { name: 'bell', get description() { return tr('Toggle terminal-bell on long turns', '切换长时间任务完成时的终端响铃'); } },
  { name: 'terminal-setup', get description() { return tr('Set up this terminal so Shift+Enter adds a new line (apply to make the changes)', '设置此终端，使 Shift+Enter 换行（apply 进行更改）'); } },
  { name: 'theme', get description() { return tr('Switch the color theme (dark / light / dim)', '切换配色主题（dark / light / dim）'); } },
  { name: 'language', get description() { return tr('Choose the language of the terminal interface and the command line: /language [en|zh|auto]', '选择终端界面和命令行的语言：/language [en|zh|auto]'); } },
  { name: 'style', get description() { return tr('Show or set the output style (how replies are written)', '显示或设置输出风格（回复的写作方式）'); } },
  { name: 'welcome', get description() { return tr('Re-show the welcome banner', '重新显示欢迎信息'); } },
  { name: 'quit', get description() { return tr('Exit OpenProgram', '退出 OpenProgram'); } },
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
        description: (c.description as string) || tr(`${(c.source_label as string) || (c.source as string)} command`, `${(c.source_label as string) || (c.source as string)} 命令`),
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
