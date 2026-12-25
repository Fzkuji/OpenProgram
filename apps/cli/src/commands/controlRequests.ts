import { randomUUID } from 'node:crypto';
import type { BackendClient, ControlReplies, WsEnvelope, WsRequest } from '../ws/client.js';
import { tr } from '../i18n.js';

export interface ControlContext {
  client: BackendClient;
  pushSystem: (text: string) => void;
  currentConversation?: string;
  branchId?: string | null;
  isCurrent?: () => boolean;
  waitingForView?: () => boolean;
  signal?: AbortSignal;
  viewSignal?: AbortSignal;
}

const replies = {
  list_projects: 'projects_list',
  move_session_to_project: 'session_moved',
  list_machines: 'machines',
  list_worktrees: 'worktrees_list',
  keep_worktree: 'keep_worktree_result',
  discard_worktree: 'discard_worktree_result',
  merge_worktree: 'merge_worktree_result',
  list_branches: 'branches_list',
  checkout_branch: 'branch_checked_out',
  rename_branch: 'branch_renamed',
  auto_name_branch: 'branch_renamed',
  delete_branch: 'branch_deleted',
  rename_session: 'session_rename_result',
  delete_session: 'session_delete_result',
  set_sandbox: 'sandbox_changed',
} as const satisfies Record<string, keyof ControlReplies>;
type Command = Extract<WsRequest, { action: keyof typeof replies }>;
type Failure = 'refused' | 'unconfirmed';

const prefix = 'ink-session-';
const pending = new WeakMap<BackendClient, Set<string>>();

export function isControlError(frame: WsEnvelope): boolean {
  const id = frame.type === 'error' ? frame.request_id :
    frame.type === 'operation_error' || frame.type === 'action_error' ? frame.data?.request_id : undefined;
  return typeof id === 'string' && id.startsWith(prefix);
}

function sameSession(ctx: ControlContext): boolean {
  return !ctx.signal?.aborted && (ctx.isCurrent?.() ?? true);
}

export function currentView(ctx: ControlContext): boolean {
  return sameSession(ctx) && !ctx.viewSignal?.aborted;
}

export function viewReady(ctx: ControlContext, label: string): boolean {
  if (ctx.waitingForView?.()) {
    ctx.pushSystem(tr(`${label} not sent: waiting for the selected branch.`, `${label} 未发送：正在等待所选分支。`));
    return false;
  }
  return currentView(ctx);
}

export type WorkerAnswer<T> = { ok: true; data: T } | { ok: false; reason: string; code: 'disconnected' | 'timeout' | 'refused' };

/** One command and the frame of type `reply` that answers its `request_id`,
 *  for a panel that shows the outcome itself. It belongs to the connection it
 *  was sent on, not to the conversation shown. */
export function askWorker<T>(client: BackendClient, command: WsRequest, reply: string, timeoutMs: number): Promise<WorkerAnswer<T>> {
  return new Promise((resolve) => {
    const request_id = prefix + randomUUID();
    let offs: Array<() => void> = [];
    const settle = (answer: WorkerAnswer<T>) => {
      clearTimeout(timeout);
      for (const off of offs) off();
      offs = [];
      resolve(answer);
    };
    const lost = () => settle({ ok: false, reason: tr('not connected to OpenProgram', '未连接到 OpenProgram'), code: 'disconnected' });
    const timeout = setTimeout(() => settle({ ok: false, reason: tr('no answer in time', '没有及时响应'), code: 'timeout' }), timeoutMs);
    timeout.unref?.();
    offs.push(client.on((frame) => {
      const isError = isControlError(frame);
      if (!isError && frame.type !== reply) return;
      const data = (frame.type === 'error' ? frame : (frame as { data?: unknown }).data) as Record<string, unknown> | undefined;
      if (data?.request_id !== request_id) return;
      if (!isError) settle({ ok: true, data: data as T });
      else settle({ ok: false, reason: String(data.error || data.code || data.message || tr('request refused', '请求被拒绝')), code: 'refused' });
    }));
    if (client.getState() !== 'connected' || !client.sendNow({ ...command, request_id } as WsRequest)) { lost(); return; }
    offs.push(client.onState((state) => { if (state !== 'connected') lost(); }));
  });
}

/** An operation is owned by its original connection and selection. Reads
 * and mutations alike need direct replies, never untagged broadcasts. */
export function requestControl<C extends Command>(
  ctx: ControlContext,
  label: string,
  command: C,
  reply: (data: ControlReplies[(typeof replies)[C['action']]]) => void,
  failed?: (cause: Failure) => void,
): boolean {
  const { client, pushSystem } = ctx;
  if (!sameSession(ctx)) return false;
  if (client.getState() !== 'connected') {
    pushSystem(tr(`${label} not sent: disconnected.`, `${label} 未发送：连接已断开。`));
    return false;
  }
  const sid = 'session_id' in command ? command.session_id ?? null : null;
  const changesView = command.action === 'checkout_branch' || command.action === 'delete_branch';
  const namesBranch = command.action === 'rename_branch' || command.action === 'auto_name_branch';
  const usesView = namesBranch || command.action === 'set_sandbox'
    || command.action === 'list_branches' || command.action === 'list_projects';
  if ((changesView || usesView) && !viewReady(ctx, label)) return false;
  const implicit = (namesBranch || command.action === 'delete_branch')
    && !('head_msg_id' in command && command.head_msg_id);
  const expected = implicit ? ctx.branchId : undefined;
  if (implicit && !expected?.trim()) {
    pushSystem(tr(`${label} not sent: the selected branch is unknown. Reload the conversation.`, `${label} 未发送：所选分支未知。请重新加载会话。`));
    return false;
  }
  // The checkout itself must outlive the view it leaves. Only requests
  // reading or acting on that view retire with its pickers.
  const signal = usesView ? ctx.viewSignal ?? ctx.signal : ctx.signal;
  const key = 'worktree_id' in command ? `worktree:${command.worktree_id}`
    : JSON.stringify([changesView || namesBranch ? 'branch-selection' : command.action, sid]);
  const active = pending.get(client) ?? new Set<string>();
  if (active.has(key)) {
    pushSystem(tr(`${label} not sent: an operation on this target is awaiting confirmation.`, `${label} 未发送：对同一目标的操作正在等待确认。`));
    return false;
  }
  pending.set(client, active);
  active.add(key);
  const request_id = prefix + randomUUID();
  const timeout = setTimeout(unconfirmed, command.action === 'auto_name_branch' ? 70_000 : 20_000);
  timeout.unref?.();
  let settled = false;
  let offState: (() => void) | undefined;
  const off = client.on(frame => {
    const error = isControlError(frame);
    if (frame.type !== replies[command.action] && !error) return;
    const data = (frame.type === 'error' ? frame : 'data' in frame ? frame.data : undefined) as
      Record<string, unknown> | undefined;
    if (data?.request_id !== request_id || (data.session_id ?? null) !== sid) return;
    if (data.action !== command.action) return;
    // A handler can fail after changing state. Verify the selected branch
    // before releasing its queued messages.
    if (error && (data.code === 'handler_error' || data.code === 'disk_full')) { unconfirmed(); return; }
    if (!error) {
      if ('project_id' in command && data.project_id !== command.project_id) return;
      if ('worktree_id' in command && data.worktree_id !== command.worktree_id) return;
      if ('head_msg_id' in command && command.head_msg_id && data.head_msg_id !== command.head_msg_id) return;
      if ('branch_id' in command && command.branch_id && !data.error && data.branch_id !== command.branch_id) return;
    }
    if (!finish() || signal?.aborted || !sameSession(ctx)) return;
    if (error || data.error || data.ok === false) {
      const reason = data.error || data.code || data.message || tr('request refused', '请求被拒绝');
      pushSystem(tr(`${label} failed: ${String(reason)}`, `${label} 失败：${String(reason)}`));
      failed?.('refused');
      return;
    }
    reply(data as ControlReplies[(typeof replies)[C['action']]]);
  });
  function finish(): boolean {
    if (settled) return false;
    settled = true;
    active.delete(key);
    off();
    offState?.();
    clearTimeout(timeout);
    signal?.removeEventListener('abort', retire);
    return true;
  }
  function retire() {
    // The REPL can retire the view before our socket listener sees the
    // disconnect. Preserve the uncertainty of a write on that connection.
    if (client.getState() === 'disconnected') unconfirmed();
    else finish();
  }
  function unconfirmed() {
    if (!finish() || !sameSession(ctx)) return;
    pushSystem(tr(`${label} unconfirmed. Check the current state before trying again.`, `${label} 未得到确认。请先查看当前状态，再决定是否重试。`));
    failed?.('unconfirmed');
  }
  signal?.addEventListener('abort', retire, { once: true });
  offState = client.onState(state => { if (state !== 'connected') unconfirmed(); });
  const guard = expected ? { expected_branch_id: expected } : {};
  if (client.sendNow({ ...command, request_id, ...guard })) return true;
  finish();
  pushSystem(tr(`${label} not sent: connection unavailable.`, `${label} 未发送：连接不可用。`));
  return false;
}
