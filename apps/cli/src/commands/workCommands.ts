/**
 * Commands about the work of a conversation that open a panel or act beside its
 * turn: side questions, private chats, the continuation after a usage limit,
 * background work, web previews, pull requests, import, backups and rewind.
 */
import type { OpenPanel } from '../screens/repl/panels/index.js';
import { limitText, type LimitContinuation } from '../screens/repl/useLimitContinuation.js';
import { errorText } from '../utils/workerApi.js';
import type { BackendClient } from '../ws/client.js';
import { askWorker } from './controlRequests.js';

export interface WorkSlashContext {
  client: BackendClient;
  pushSystem: (text: string) => void;
  currentConversation?: string;
  openPanel: (panel: OpenPanel) => void;
  /** False while an answer is awaited. */
  askSideQuestion: (question: string) => boolean;
  startPrivateChat: () => void;
  limit: { view: LimitContinuation | null; change: (action: 'cancel' | 'continue') => Promise<LimitContinuation | null> };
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
  if (word && word !== 'cancel') { ctx.pushSystem('Usage: /continue  or  /continue cancel'); return; }
  if (!view) { ctx.pushSystem('No usage limit ended the last reply of this conversation.'); return; }
  if (view.state === 'not_continued') { ctx.pushSystem(limitText(view, Date.now() / 1000)); return; }
  if (word === 'cancel') {
    if (view.state !== 'waiting') { ctx.pushSystem('Nothing waits to be continued.'); return; }
    change('cancel').then(
      () => ctx.pushSystem('The conversation does not go on by itself. /continue takes that back.'),
      (error) => ctx.pushSystem(`Not cancelled: ${errorText(error)}`),
    );
    return;
  }
  if (view.state === 'waiting') { ctx.pushSystem('It goes on by itself when the limit resets.'); return; }
  change('continue').then(
    (now) => { if (now?.state !== 'waiting') ctx.pushSystem('The conversation goes on.'); },
    (error) => ctx.pushSystem(`Not continued: ${errorText(error)}`),
  );
}

/** True when the line is one of these commands and was carried out. */
export function handleWorkSlash(line: string, ctx: WorkSlashContext): boolean {
  const [head = '', ...rest] = line.trim().split(/\s+/);
  const ofConversation = (panel: OpenPanel, name: string): true => {
    if (ctx.currentConversation) ctx.openPanel(panel);
    else ctx.pushSystem(`/${name} belongs to a conversation. Send a message or /resume one first.`);
    return true;
  };
  switch (head.toLowerCase()) {
    case '/btw': {
      const question = line.trim().slice(head.length).trim();
      if (!ctx.currentConversation) {
        ctx.pushSystem('There is nothing in this conversation to ask about yet.');
        return true;
      }
      if (question && !ctx.askSideQuestion(question)) ctx.pushSystem('Wait for the answer to the side question before.');
      ctx.openPanel({ kind: 'side_question' });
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
    case '/preview': return ofConversation({ kind: 'preview' }, 'preview');
    case '/import':
      // all, an app, history and undo are the Worker's command.
      if (rest.length) return false;
      ctx.openPanel({ kind: 'import' });
      return true;
    case '/backup':
      ctx.openPanel({ kind: 'backup' });
      return true;
    case '/pr': {
      const number = rest[0] === undefined ? undefined : Number(rest[0].replace(/^#/, ''));
      if (number !== undefined && !(Number.isSafeInteger(number) && number > 0)) {
        ctx.pushSystem('Usage: /pr  or  /pr <number>');
        return true;
      }
      void projectFolder(ctx).then((folder) => ctx.openPanel({ kind: 'pull_requests', ...folder, number }));
      return true;
    }
    case '/mcp':
      if (rest[0]?.toLowerCase() === 'finish') {
        if (rest[1]) ctx.openPanel({ kind: 'finish_sign_in', name: rest[1] });
        else ctx.pushSystem('Usage: /mcp finish <name>  (a sign-in in a browser on another computer)');
        return true;
      }
      if (rest[0]?.toLowerCase() !== 'connect') return false;
      ctx.openPanel({ kind: 'services', name: rest[1] });
      return true;
    default: return false;
  }
}
