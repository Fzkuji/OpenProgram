/**
 * Commands about the work of a conversation that open a panel or act beside its
 * turn: side questions, private chats, the continuation after a usage limit,
 * background work, web previews, the project's commands, the review of a
 * folder's files, pull requests, import, backups and rewind.
 */
import { isAbsolute, relative } from 'node:path';
import { folderTarget, runNamed } from '../screens/repl/panels/CommandsPanel.js';
import { boardAct, boardPath, shortTaskId, type Board } from '../screens/repl/panels/BoardPanel.js';
import { checkoutTreeTarget } from '../screens/repl/panels/TreePanel.js';
import type { OpenPanel } from '../screens/repl/panels/index.js';
import { limitText, type LimitContinuation } from '../screens/repl/useLimitContinuation.js';
import { errorText, workerJson } from '../utils/workerApi.js';
import type { BackendClient } from '../ws/client.js';
import { askWorker } from './controlRequests.js';
import { runTurnUndo } from './turnUndo.js';
import { tr } from '../i18n.js';

export interface WorkSlashContext {
  client: BackendClient;
  pushSystem: (text: string) => void;
  currentConversation?: string;
  busy?: boolean;
  openPanel: (panel: OpenPanel) => void;
  /** False while an answer is awaited. */
  askSideQuestion: (question: string) => boolean;
  startPrivateChat: () => void;
  /** Gives up the models chosen for the next message; false when none are. */
  stopComparing: () => boolean;
  limit: { view: LimitContinuation | null; change: (action: 'cancel' | 'continue') => Promise<LimitContinuation | null> };
  lastFileTurn?: (direction: 'revert' | 'reapply') => { msgId: string; fileCount?: number; reverted?: boolean } | null;
  lastRevertedTurnId?: () => string | null;
  rememberRevertedTurn?: (msgId: string | null) => void;
  reloadConversation?: (notice?: string) => void;
  checkoutBranch?: (headMsgId: string) => void;
}

/** The folder of the conversation's project, with the machine that has it when
 *  that is another one, else the folder the terminal was started in. */
async function projectFolder(ctx: WorkSlashContext): Promise<{ path: string; machineId?: string }> {
  const reply = await askWorker<{ projects?: Array<{ id: string; path?: string | null; machine_id?: string | null }>; current_project_id?: string | null }>(
    ctx.client, { action: 'list_projects', session_id: ctx.currentConversation }, 'projects_list', 20_000,
  );
  const own = reply.ok && ctx.currentConversation
    ? reply.data.projects?.find((project) => project.id === reply.data.current_project_id) : undefined;
  if (!own?.path) return { path: process.cwd() };
  return { path: own.path, ...(own.machine_id && own.machine_id !== 'local' ? { machineId: own.machine_id } : {}) };
}

function continueAfterLimit(ctx: WorkSlashContext, word: string): void {
  const { view, change } = ctx.limit;
  if (word && word !== 'cancel') { ctx.pushSystem(tr('Usage: /continue  or  /continue cancel', '用法：/continue 或 /continue cancel')); return; }
  if (!view) { ctx.pushSystem(tr('No usage limit ended the last reply of this conversation.', '此对话的最近一条回复不是因用量限制而结束的。')); return; }
  if (view.state === 'not_continued') { ctx.pushSystem(limitText(view, Date.now() / 1000)); return; }
  if (word === 'cancel') {
    if (view.state !== 'waiting') { ctx.pushSystem(tr('Nothing waits to be continued.', '没有等待继续的内容。')); return; }
    change('cancel').then(
      () => ctx.pushSystem(tr('The conversation does not go on by itself. /continue takes that back.', '对话不会自动继续。用 /continue 可恢复。')),
      (error) => ctx.pushSystem(tr(`Not cancelled: ${errorText(error)}`, `未取消：${errorText(error)}`)),
    );
    return;
  }
  if (view.state === 'waiting') { ctx.pushSystem(tr('It goes on by itself when the limit resets.', '用量限制重置后会自动继续。')); return; }
  change('continue').then(
    (now) => { if (now?.state !== 'waiting') ctx.pushSystem(tr('The conversation goes on.', '对话继续进行。')); },
    (error) => ctx.pushSystem(tr(`Not continued: ${errorText(error)}`, `未继续：${errorText(error)}`)),
  );
}

/** The project of the conversation, else the one the terminal was started in. */
async function boardProject(ctx: WorkSlashContext): Promise<string | undefined> {
  const reply = await askWorker<{ projects?: Array<{ id: string; path?: string | null; is_default?: boolean; machine_id?: string | null }>; current_project_id?: string | null }>(
    ctx.client, { action: 'list_projects', session_id: ctx.currentConversation }, 'projects_list', 20_000,
  );
  if (!reply.ok) throw new Error(reply.reason);
  if (ctx.currentConversation && reply.data.current_project_id) return reply.data.current_project_id;
  const holds = (path: string) => { const rest = relative(path, process.cwd()); return rest === '' || (!rest.startsWith('..') && !isAbsolute(rest)); };
  return reply.data.projects
    ?.filter((one) => one.path && (!one.machine_id || one.machine_id === 'local') && (one.is_default ? relative(one.path, process.cwd()) === '' : holds(one.path)))
    .sort((a, b) => (b.path?.length ?? 0) - (a.path?.length ?? 0))[0]?.id;
}

const BOARD_USAGE = () => tr('Usage: /board  or  /board add <title>, /board plan <goal>, /board back <task> <what is missing>, /board limit <dollars or none>', '用法：/board 或 /board add <title>、/board plan <goal>、/board back <task> <缺少的内容>、/board limit <美元金额或 none>');

async function board(ctx: WorkSlashContext, word: string, text: string): Promise<void> {
  try {
    const projectId = await boardProject(ctx);
    if (!projectId) { ctx.pushSystem(tr('This folder is no project yet. Send a message here first; then it has a board.', '此文件夹还不是项目。请先在这里发送一条消息，之后便会有看板。')); return; }
    if (word === 'add') {
      const { item_id } = await boardAct(projectId, 'add', { title: text });
      ctx.pushSystem(tr(`Added to the board: ${text}${item_id ? ` (${shortTaskId(item_id)})` : ''}. /board starts it.`, `已添加到看板：${text}${item_id ? ` (${shortTaskId(item_id)})` : ''}。用 /board 启动。`));
    } else if (word === 'plan') {
      await boardAct(projectId, 'plan', { goal: text });
      ctx.pushSystem(tr('An agent splits the goal into tasks. /board shows them and opens its conversation.', 'Agent 正在把目标拆分为任务。/board 可显示任务并打开它的对话。'));
    } else if (word === 'back') {
      const [typed = '', ...rest] = text.split(/\s+/);
      const { items } = await workerJson<Board>(boardPath(projectId));
      const found = items.filter((one) => one.id === typed || shortTaskId(one.id) === typed.toLowerCase());
      if (found.length !== 1 || !rest.length) { ctx.pushSystem(found.length ? BOARD_USAGE() : tr(`There is no task ${typed} on this board.`, `看板上没有任务 ${typed}。`)); return; }
      await boardAct(projectId, 'send_back', { item_id: found[0]!.id, note: rest.join(' ') });
      ctx.pushSystem(tr(`Sent back: ${found[0]!.title}. Its agent goes on.`, `已退回：${found[0]!.title}。它的 Agent 会继续处理。`));
      return;
    } else if (word === 'limit') {
      const none = ['none', 'off'].includes(text.trim().toLowerCase());
      const amount = Number(text.trim().replace(/^\$/, ''));
      if (!none && !(amount >= 0.01 && amount < 1_000_000)) { ctx.pushSystem(BOARD_USAGE()); return; }
      await boardAct(projectId, 'settings', { budget_usd: none ? null : amount });
      ctx.pushSystem(none ? tr('The board has no cost limit.', '看板不再限制费用。') : tr(`The board spends at most $${amount.toFixed(2)}.`, `看板最多花费 $${amount.toFixed(2)}。`));
    }
    ctx.openPanel({ kind: 'board', projectId });
  } catch (error) {
    ctx.pushSystem(tr(`The board: ${errorText(error)}`, `看板：${errorText(error)}`));
  }
}

/** True when the line is one of these commands and was carried out. */
export function handleWorkSlash(line: string, ctx: WorkSlashContext): boolean {
  const [head = '', ...rest] = line.trim().split(/\s+/);
  const ofConversation = (panel: OpenPanel, name: string): true => {
    if (ctx.currentConversation) ctx.openPanel(panel);
    else ctx.pushSystem(tr(`/${name} belongs to a conversation. Send a message or /resume one first.`, `/${name} 属于某个对话。请先发送消息，或用 /resume 恢复对话。`));
    return true;
  };
  switch (head.toLowerCase()) {
    case '/btw': {
      const question = line.trim().slice(head.length).trim();
      if (!ctx.currentConversation) {
        ctx.pushSystem(tr('There is nothing in this conversation to ask about yet.', '此对话中还没有可以提问的内容。'));
        return true;
      }
      if (question && !ctx.askSideQuestion(question)) ctx.pushSystem(tr('Wait for the answer to the side question before.', '请等待上一个附带问题的回答。'));
      ctx.openPanel({ kind: 'side_question' });
      return true;
    }
    case '/compare': {
      const word = (rest[0] ?? '').toLowerCase();
      if (word === 'off') ctx.pushSystem(ctx.stopComparing() ? tr('The next message goes to one model.', '下一条消息只发给一个模型。') : tr('No models are chosen for the next message.', '尚未为下一条消息选择模型。'));
      else if (word === 'replies') return ofConversation({ kind: 'compare', view: 'replies' }, 'compare replies');
      else if (word && word !== 'new') ctx.pushSystem(tr('Usage: /compare  or  /compare new, replies, off', '用法：/compare 或 /compare new、replies、off'));
      else ctx.openPanel({ kind: 'compare', view: word ? 'choose' : 'auto' });
      return true;
    }
    case '/private':
      ctx.startPrivateChat();
      return true;
    case '/continue':
      continueAfterLimit(ctx, (rest[0] ?? '').toLowerCase());
      return true;
    case '/running': return ofConversation({ kind: 'running' }, 'running');
    case '/rewind': return ofConversation({ kind: 'rewind' }, 'rewind');
    case '/tree': {
      const target = rest.join(' ').trim();
      if (target && ctx.currentConversation && ctx.checkoutBranch) {
        void checkoutTreeTarget(target, {
          client: ctx.client,
          sessionId: ctx.currentConversation,
          pushSystem: ctx.pushSystem,
          checkoutBranch: ctx.checkoutBranch,
        });
        return true;
      }
      return ofConversation({ kind: 'tree' }, 'tree');
    }
    case '/undo':
      void runTurnUndo('revert', rest.join(' ').trim(), {
        client: ctx.client,
        pushSystem: ctx.pushSystem,
        currentConversation: ctx.currentConversation,
        busy: ctx.busy,
        lastFileTurn: ctx.lastFileTurn,
        lastRevertedTurnId: ctx.lastRevertedTurnId,
        rememberRevertedTurn: ctx.rememberRevertedTurn,
        reload: ctx.reloadConversation,
      });
      return true;
    case '/redo':
      void runTurnUndo('reapply', rest.join(' ').trim(), {
        client: ctx.client,
        pushSystem: ctx.pushSystem,
        currentConversation: ctx.currentConversation,
        busy: ctx.busy,
        lastFileTurn: ctx.lastFileTurn,
        lastRevertedTurnId: ctx.lastRevertedTurnId,
        rememberRevertedTurn: ctx.rememberRevertedTurn,
        reload: ctx.reloadConversation,
      });
      return true;
    case '/preview': return ofConversation({ kind: 'preview' }, 'preview');
    case '/run':
      if (rest.length) void runNamed(ctx.client, folderTarget(ctx.currentConversation), line.trim().slice(head.length).trim(), ctx.pushSystem);
      else ctx.openPanel({ kind: 'commands' });
      return true;
    case '/trust':
      ctx.openPanel({ kind: 'trust' });
      return true;
    case '/import':
      // all, an app, history and undo are the Worker's command.
      if (rest.length) return false;
      ctx.openPanel({ kind: 'import' });
      return true;
    case '/board': {
      const word = (rest[0] ?? '').toLowerCase();
      const text = line.trim().slice(head.length).trim().slice(word.length).trim();
      if (word && !(['add', 'plan', 'back', 'limit'].includes(word) && text)) ctx.pushSystem(BOARD_USAGE());
      else void board(ctx, word, text);
      return true;
    }
    case '/computers':
      ctx.openPanel({ kind: 'computers' });
      return true;
    case '/continue-on': return ofConversation({ kind: 'computers', moving: true }, 'continue-on');
    case '/backup':
      ctx.openPanel({ kind: 'backup' });
      return true;
    case '/share':
      ctx.openPanel({ kind: 'share' });
      return true;
    case '/storage':
      ctx.openPanel({ kind: 'storage' });
      return true;
    case '/pr': {
      const number = rest[0] === undefined ? undefined : Number(rest[0].replace(/^[#!]/, ''));
      if (number !== undefined && !(Number.isSafeInteger(number) && number > 0)) {
        ctx.pushSystem(tr('Usage: /pr  or  /pr <number>', '用法：/pr 或 /pr <number>'));
        return true;
      }
      void projectFolder(ctx).then((folder) => ctx.openPanel({ kind: 'pull_requests', ...folder, number }));
      return true;
    }
    case '/mcp':
      if (rest[0]?.toLowerCase() === 'finish') {
        if (rest[1]) ctx.openPanel({ kind: 'finish_sign_in', name: rest[1] });
        else ctx.pushSystem(tr('Usage: /mcp finish <name>  (a sign-in in a browser on another computer)', '用法：/mcp finish <name>（在另一台电脑的浏览器中登录时）'));
        return true;
      }
      if (rest[0]?.toLowerCase() !== 'connect') return false;
      ctx.openPanel({ kind: 'services', name: rest[1] });
      return true;
    default: return false;
  }
}
