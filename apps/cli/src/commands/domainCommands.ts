import { currentView, requestControl, viewReady, type ControlContext } from './controlRequests.js';
import { branchDeletedOutcome } from '../screens/repl/wsHandlers/branchDeleted.js';
import type { BranchRow, HarnessRow, PickerKind, ProjectRow } from '../screens/repl/types.js';
import { backendBase, backendFetch } from '../utils/backend.js';
import { redactionCommand } from './redactionCommand.js';
import { SLASH_COMMANDS } from './registry.js';
import { EVENT_VERBS, eventTaskCommand, type EventVerb } from './eventTasks.js';
import { padCells } from '../theme/paint.js';
import { stringWidth } from '../runtime/ink/stringWidth.js';
import {
  gatewayQuotas, gatewayStatus, httpError, modelRows, remoteStatus, taskChange, taskRows, voiceStatus,
} from './workerResponses.js';
import { countText, dateText } from '../../../web/lib/i18n/format.ts';
import { tr } from '../i18n.js';

/** Slash commands safe or needed mid-turn so they run immediately instead of waiting for its end. */
export const URGENT_SLASH_COMMANDS: ReadonlySet<string> = new Set([
  'steer',
  'goal',
  'jobs',
  'permissions',
  'btw',
  'compare',
  'continue',
  'running',
  'preview',
  'run',
  'trust',
  'pr',
  'mcp',
  'backup',
  'computers',
  'continue-on',
  'board',
  'storage',
  'share',
  'usage',
  'cost',
  'session',
  'branch',
  'branches',
  'tree',
  'harness',
  'harnesses',
  'project',
  'projects',
  'worktree',
  'worktrees',
  'scheduler',
  'gateway',
  'remote-access',
  'voice',
  'redaction',
  'models',
  'help',
  'clear',
  'exit',
  'quit',
]);

export function isUrgentSlashCommand(text: string): boolean {
  const trimmed = text.trim();
  if (!trimmed.startsWith('/')) return false;
  const cmd = trimmed.slice(1).split(/\s+/)[0]?.toLowerCase() ?? '';
  // Its panel does not touch the turn; with words it is a command of the Worker, sent as a message.
  if (/^\/import$/i.test(trimmed)) return true;
  return URGENT_SLASH_COMMANDS.has(cmd);
}

/** A command that the terminal carries out itself, once the turn that runs has ended. */
export function waitsForTurn(text: string): boolean {
  const name = /^\/(\S+)/.exec(text)?.[1]?.toLowerCase();
  return !isUrgentSlashCommand(text) && SLASH_COMMANDS.some((command) => command.name === name);
}

export interface SessionPickerContext extends ControlContext {
  startCheckout?: () => void;
  finishCheckout?: (result: 'switched' | 'unchanged' | 'refused' | 'unconfirmed', branch?: string) => void;
}

export interface DomainSlashContext extends SessionPickerContext {
  submitGoal: (command: string, startsTurn: boolean) => void;
  openPicker: (kind: Exclude<PickerKind, null>) => void;
  setBranchesList?: (items: BranchRow[]) => void;
  setConversationTitle?: (title: string | undefined) => void;
  resetConversation?: () => void;
  setHarnessesList?: (items: HarnessRow[]) => void;
  setProjectsList?: (items: ProjectRow[]) => void;
}

/** The agents the general ACP engine runs (runtime/harnesses/acp/agents.py). */
const ACP_AGENT = /^(?:grok|opencode|pi|goose|copilot|acp-.+)$/;

async function fetchJson<T>(
  path: string,
  init?: RequestInit,
): Promise<{ ok: true; data: T } | { ok: false; error: string; uncertain: boolean }> {
  // The gateway can spend up to 12 seconds waiting for its quota fallback.
  const signal = init?.signal ?? AbortSignal.timeout(20_000);
  try {
    const resp = await backendFetch(`${backendBase()}${path}`, { ...init, signal });
    const body: unknown = await resp.json().catch(() => undefined);
    signal.throwIfAborted();
    if (!resp.ok) {
      const rejected = resp.status >= 400 && resp.status < 500 && resp.status !== 408;
      return { ok: false, error: httpError(resp.status, body), uncertain: !rejected };
    }
    if (resp.status !== 200 || !body || typeof body !== 'object'
      || ('error' in body && body.error) || ('ok' in body && body.ok === false)) {
      return { ok: false, error: tr('invalid Worker response', 'Worker 的响应无效'), uncertain: true };
    }
    return { ok: true, data: body as T };
  } catch {
    return { ok: false, error: signal.aborted ? tr('request timed out', '请求超时') : tr('connection failed', '连接失败'), uncertain: true };
  }
}

function requestStatus(
  ctx: DomainSlashContext, command: string, path: string, project: (data: unknown) => string | null,
  change?: { method: 'PATCH' | 'PUT'; body: Record<string, boolean>; check: string },
): void {
  const init = change && {
    method: change.method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(change.body),
  };
  void fetchJson<unknown>(path, init).then(res => {
    const text = res.ok ? project(res.data) : null;
    if (text !== null) { ctx.pushSystem(text); return; }
    const reason = res.ok ? tr('invalid Worker response', 'Worker 的响应无效') : res.error;
    if (!change) ctx.pushSystem(tr(`${command} failed (${reason}).`, `${command} 失败（${reason}）。`));
    else if (!res.ok && !res.uncertain) ctx.pushSystem(tr(`${command} rejected (${reason}).`, `${command} 被拒绝（${reason}）。`));
    else ctx.pushSystem(tr(`${command} unconfirmed (${reason}). Check ${change.check} before retrying.`, `${command} 未得到确认（${reason}）。重试前请查看 ${change.check}。`));
  });
}

function formatTableLines(rows: string[][]): string[] {
  if (!rows.length) return [];
  const cols = Math.max(...rows.map((r) => r.length));
  const widths = Array.from({ length: cols }, (_, c) =>
    Math.max(...rows.map((r) => stringWidth(r[c] ?? ''))),
  );
  return rows.map((r) =>
    r.map((cell, i) => (i === cols - 1 ? cell : padCells(cell, widths[i]!))).join('  ').trimEnd(),
  );
}

function requireSession(ctx: ControlContext, cmd: string): string | null {
  if (ctx.currentConversation) return ctx.currentConversation;
  ctx.pushSystem(tr(`/${cmd} needs an active conversation.`, `/${cmd} 需要一个活动对话。`));
  return null;
}

function moveProject(ctx: SessionPickerContext, sid: string, projectId: string): void {
  requestControl(ctx, '/project move', {
    action: 'move_session_to_project', session_id: sid, project_id: projectId,
  }, data => {
    if (data.ok !== true) { ctx.pushSystem(tr('/project move unconfirmed.', '/project move 未得到确认。')); return; }
    ctx.pushSystem(tr(`Moved session ${sid} -> project ${projectId}.`, `已将对话 ${sid} 移至项目 ${projectId}。`));
  });
}

/** An ACP agent's sign-in is known once it was asked or a turn ran in it. */
export function signInState(harness: HarnessRow): string {
  if (harness.error === 'this_computer_only') return tr('this computer only', '仅限本机');
  if (harness.error === 'unreachable') return tr('no answer', '没有响应');
  if (harness.missingEnv?.length) return tr(`no value for ${harness.missingEnv.join(', ')}`, `缺少 ${harness.missingEnv.join(', ')} 的值`);
  if (harness.checkError) return tr('did not start', '未能启动');
  if (!harness.signedIn) return tr('signed-out', '未登录');
  return harness.signIn?.state === 'unknown' ? tr('sign-in unknown', '登录状态未知') : tr('signed-in', '已登录');
}

/** The agents are those of the machine the conversation's project is on. */
function ofConversation(path: string, sessionId?: string): string {
  return sessionId ? `${path}?session_id=${encodeURIComponent(sessionId)}` : path;
}

/** What to run to install an agent or sign in, on the machine it was looked for on. */
function setupSteps(harness: HarnessRow): string[] {
  const { setup } = harness;
  if (!setup) return [];
  const then = setup.then ? tr(` and enter ${setup.then}`, `（并输入 ${setup.then}）`) : '';
  return [
    ...(setup.connect ? [tr(`  Open a terminal there: ${setup.connect}`, `  在那台电脑上打开终端：${setup.connect}`)] : []),
    ...(harness.installed ? [] : [tr(`  Install: ${setup.install || tr(`see ${setup.url ?? tr('its documentation', '其文档')}`, `参见 ${setup.url ?? tr('its documentation', '其文档')}`)}`, `  安装：${setup.install || tr(`see ${setup.url ?? tr('its documentation', '其文档')}`, `参见 ${setup.url ?? tr('its documentation', '其文档')}`)}`)]),
    ...(harness.signedIn || !setup.signIn ? [] : [tr(`  Sign in: ${setup.signIn}${then}`, `  登录：${setup.signIn}${then}`)]),
    tr(`  Then: /harness check ${harness.id}`, `  然后：/harness check ${harness.id}`),
  ];
}

/** Ask an ACP agent whether it is signed in, before a message is sent to it. `asked` by the
 *  person: say what was found either way. */
function checkHarness(ctx: SessionPickerContext, id: string, asked: boolean): void {
  void fetchJson<{ harness?: HarnessRow }>(ofConversation(`/api/harnesses/${encodeURIComponent(id)}/check`, ctx.currentConversation), {
    // An agent that starts for the first time can take a minute.
    method: 'POST', signal: AbortSignal.timeout(150_000),
  }).then(res => {
    if (!currentView(ctx)) return;
    if (!res.ok) { if (asked) ctx.pushSystem(tr(`/harness check failed: ${res.error}`, `/harness check 失败：${res.error}`)); return; }
    const found = res.data?.harness;
    if (!found) return;
    const label = found.label || found.id;
    if (found.error === 'this_computer_only') {
      if (asked) ctx.pushSystem(tr(`${label} runs on this computer only, and this conversation's project is on another machine.`, `${label} 只能在本机运行，而此对话的项目位于另一台电脑上。`));
      return;
    }
    if (found.missingEnv?.length) {
      ctx.pushSystem(tr(`${label} has no value for ${found.missingEnv.join(', ')} on this computer. Enter it in the web interface under Settings, Third-Party Clients, or run \`openprogram harnesses edit ${found.id} --env ${found.missingEnv[0]}=VALUE\`.`, `本机上的 ${label} 缺少 ${found.missingEnv.join(', ')} 的值。请在网页界面的“设置 → 第三方客户端”中填写，或运行 \`openprogram harnesses edit ${found.id} --env ${found.missingEnv[0]}=VALUE\`。`));
      return;
    }
    if (found.checkError || found.error === 'unreachable') {
      ctx.pushSystem(found.checkError || found.detail || tr('The machine of this conversation does not answer.', '此对话所在的电脑没有响应。'));
      return;
    }
    if (!found.installed) {
      if (asked) {
        ctx.pushSystem(found.id.startsWith('acp-') && !found.setup?.machine
          ? tr(`The command of ${label} was not found on this computer. Install it, or change the command with \`openprogram harnesses edit ${found.id} --command ...\`.`, `在本机上未找到 ${label} 的命令。请安装它，或用 \`openprogram harnesses edit ${found.id} --command ...\` 更改命令。`)
          : [tr(`${label} is not installed on ${found.setup?.machine || tr('this computer', '本机')}.`, `${found.setup?.machine || tr('this computer', '本机')} 上未安装 ${label}。`), ...setupSteps(found)].join('\n'));
      }
      return;
    }
    if (!found.signedIn && found.setup) {
      const where = found.setup.machine ? tr(` on ${found.setup.machine}`, `（${found.setup.machine}）`) : '';
      ctx.pushSystem([tr(`${label} is not signed in${where}.`, `${label}${where} 未登录。`), ...setupSteps(found)].join('\n'));
      return;
    }
    if (!found.signedIn) {
      const how = found.signIn?.command
        ? tr(` Run \`${found.signIn.command}\` in a terminal${found.signIn.then ? tr(` and enter ${found.signIn.then}`, `（并输入 ${found.signIn.then}）`) : ''}, then /harness check ${found.id}.`, ` 请在终端${found.signIn.then ? tr(` and enter ${found.signIn.then}`, `（并输入 ${found.signIn.then}）`) : ''}中运行 \`${found.signIn.command}\`，然后执行 /harness check ${found.id}。`)
        : tr(' Sign in with its own command.', ' 请使用它自己的命令登录。');
      ctx.pushSystem(tr(`${label} is not signed in.${how}`, `${label} 未登录。${how}`));
      return;
    }
    if (asked) {
      ctx.pushSystem(`${label}: ${signInState(found)}${tr('. Models: ', '。模型：')}${
        (found.models ?? []).map(model => model.label || model.id).join(', ') || '-'}`);
    }
  });
}

interface AgentConversation { source_id: string; title: string; state: string; updated_at?: number; cwd?: string | null }

/** Conversations an ACP agent keeps itself: listed, or with `ids` ("all" for the new ones) imported
 *  a few at a time. The agent is started for it; nothing is sent to a model. */
async function importConversations(ctx: SessionPickerContext, id: string, ids: string[]): Promise<void> {
  const url = `/api/harnesses/${encodeURIComponent(id)}/sessions`;
  const say = ctx.pushSystem; // about no conversation: said wherever the person is by then
  const listed = await agentAnswer<{ candidates: AgentConversation[] }>(url);
  if ('error' in listed) { say(tr(`/harness import failed: ${listed.error}`, `/harness import 失败：${listed.error}`)); return; }
  const rows = listed.data.candidates;
  const open = rows.filter(row => row.state === 'new' || row.state === 'updated');
  // Read before, by an agent that gives no time: only an import tells whether they went on.
  const unchecked = rows.filter(row => row.state === 'unchecked');
  if (!ids.length) {
    const again = unchecked.length
      ? tr(`The agent does not say when its conversations were last active. /harness import ${id} all reads the ${unchecked.length} that were read before again, and adds what is new.`, `该 Agent 不提供对话的最近活动时间。/harness import ${id} all 会重新读取之前读过的 ${unchecked.length} 个对话，并添加新内容。`)
      : '';
    if (!open.length && again) { say(again); return; }
    if (!open.length) { say(rows.length ? tr('Its conversations are all here already.', '它的对话都已在这里。') : tr('No conversations found on this computer.', '本机上没有找到对话。')); return; }
    const shown = open.slice(0, 20).map(row => [
      row.source_id, row.state, dateText(tr, row.updated_at, 'date') || '-', row.title,
    ]);
    say([
      tr(`${open.length} to import:`, `可导入 ${open.length} 个：`), ...formatTableLines(shown),
      ...(open.length > shown.length ? [tr(`… and ${open.length - shown.length} more`, `… 另有 ${open.length - shown.length} 个`)] : []),
      tr(`Import them with /harness import ${id} all, or /harness import ${id} <session id>.`, `导入方式：/harness import ${id} all，或 /harness import ${id} <session id>。`),
      ...(again ? [again] : []),
    ].join('\n'));
    return;
  }
  const wanted = ids[0] === 'all' ? [...open, ...unchecked].map(row => row.source_id) : ids;
  const unknown = ids[0] === 'all' ? [] : ids.filter(one => !rows.some(row => row.source_id === one));
  if (unknown.length) { say(tr(`Not one of its conversations: ${unknown.join(', ')}`, `不是它的对话：${unknown.join(', ')}`)); return; }
  if (!wanted.length) { say(tr('Nothing new to import.', '没有新内容可导入。')); return; }
  let done = 0; let failed = 0;
  for (let at = 0; at < wanted.length; at += 4) {
    const reply = await agentAnswer<{ results: { status: string }[] }>(`${url}/import`, { ids: wanted.slice(at, at + 4) });
    if ('error' in reply) { say(tr(`Imported ${done}, then stopped: ${reply.error}`, `已导入 ${done} 个，随后停止：${reply.error}`)); return; }
    for (const { status } of reply.data.results) {
      if (status === 'created' || status === 'appended') done += 1;
      if (status === 'failed') failed += 1;
    }
  }
  say(tr(`Imported ${done} conversation${done === 1 ? '' : 's'}${failed ? tr(`; ${failed} could not be read`, `；${failed} 个无法读取`) : ''}. /resume opens them.`, `已导入 ${done} 个对话${failed ? tr(`; ${failed} could not be read`, `；${failed} 个无法读取`) : ''}。用 /resume 打开。`));
}

/** Why an agent's conversations could not be read, by the Worker's code. */
const HISTORY_ERRORS: Record<string, string> = {
  get not_supported() { return tr('the agent does not list its conversations to other programs.', '该 Agent 不向其他程序提供对话列表。'); },
  get not_signed_in() { return tr('the agent is not signed in; /harness check says how to.', '该 Agent 未登录；/harness check 会说明如何登录。'); },
  get not_installed() { return tr('the agent is not installed on this computer.', '本机未安装该 Agent。'); },
  get unknown_harness() { return tr('not an ACP agent; /harness list shows the ids.', '不是 ACP Agent；/harness list 可查看 ID。'); },
};

async function agentAnswer<T>(path: string, body?: object): Promise<{ data: T } | { error: string }> {
  try {
    const resp = await backendFetch(`${backendBase()}${path}`, {
      signal: AbortSignal.timeout(600_000),
      ...(body ? { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) } : {}),
    });
    const said = await resp.json().catch(() => undefined) as { code?: string } | undefined;
    if (resp.ok && said) return { data: said as T };
    return { error: HISTORY_ERRORS[said?.code ?? ''] ?? httpError(resp.status, said) };
  } catch {
    return { error: tr('connection failed', '连接失败') };
  }
}

function switchHarness(ctx: SessionPickerContext, sid: string, harness: string): void {
  if (!currentView(ctx)) return;
  void fetchJson<{
    session_id?: string; branch_id?: string; switched?: boolean; unchanged?: boolean; chat?: { harness?: string | null };
  }>(`/api/sessions/${encodeURIComponent(sid)}/harness`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ harness, branch_id: ctx.branchId || undefined }),
  }).then(res => {
    if (!currentView(ctx)) return;
    if (!res.ok) {
      // What is missing, and what to run where the conversation's project is.
      if (res.error.endsWith(' harness_unavailable')) checkHarness(ctx, harness, true);
      else ctx.pushSystem(tr(`/harness failed: ${res.error}`, `/harness 失败：${res.error}`));
    } else {
      const data = res.data;
      const confirmed = data?.unchanged === true || (data?.switched === true
        && (!ctx.branchId || data.branch_id === ctx.branchId)
        && !!data.chat && (data.chat.harness ?? 'openprogram') === harness);
      if (data?.session_id !== sid || !confirmed) ctx.pushSystem(tr('/harness unconfirmed. Check the session settings.', '/harness 未得到确认。请检查对话设置。'));
      else {
        ctx.pushSystem(tr(`Harness set to ${harness}.`, `执行 harness 已设为 ${harness}。`));
        if (ACP_AGENT.test(harness)) checkHarness(ctx, harness, false);
      }
    }
  });
}

function checkoutBranch(ctx: SessionPickerContext, sid: string, head: string): void {
  const sent = requestControl(ctx, '/branch checkout', {
    action: 'checkout_branch', session_id: sid, head_msg_id: head,
  }, data => {
    if (data.ok !== true) ctx.finishCheckout?.('unconfirmed');
    else ctx.finishCheckout?.('switched', data.active_branch_id);
  }, cause => ctx.finishCheckout?.(cause));
  if (sent) {
    ctx.startCheckout?.();
    ctx.pushSystem(tr(`Checking out ${head}…`, `正在检出 ${head}…`));
  }
}

export function applySessionChoice(
  ctx: SessionPickerContext, kind: 'branch' | 'harness' | 'project', value: string,
): void {
  if (!viewReady(ctx, `/${kind}`)) return;
  const sid = requireSession(ctx, kind);
  if (!sid || !value) return;
  if (kind === 'branch') checkoutBranch(ctx, sid, value);
  else if (kind === 'project') moveProject(ctx, sid, value);
  else switchHarness(ctx, sid, value);
}

function usagePrice(value: unknown, unknown: boolean): string {
  if (typeof value !== 'number' || !Number.isFinite(value)) return tr('unknown', '未知');
  const price = `$${value.toFixed(4)}`;
  if (!unknown) return price;
  return value > 0 ? tr(`unknown (priced subtotal ${price})`, `未知（已计价部分小计 ${price}）`) : 'unknown';
}

// The Worker accepts free-text objectives. Ink previously accepted only
// controls, so an unknown verb here must never silently start a Goal.
const goalControls = new Set(['status', 'help', 'pause', 'resume', 'wake', 'verify', 'cancel', 'clear', 'off', 'stop']);
const goalWithArgs = new Set(['edit', 'budget', 'deadline', 'persistent', 'set', '--set']);
const goalUsage = () => tr('Use /goal set <objective> to start a Goal or /goal help for controls.', '用 /goal set <objective> 开始一个目标，用 /goal help 查看控制命令。');

/**
 * Handle wave-B/C domain & CRUD slash commands before legacy handler.ts.
 * Returns true if the line matched and was handled.
 */
export function handleDomainSlash(line: string, ctx: DomainSlashContext): boolean {
  const trimmed = line.trim();
  if (!trimmed.startsWith('/')) return false;
  const parts = trimmed.slice(1).split(/\s+/);
  const cmd = (parts[0] ?? '').toLowerCase();
  const rest = parts.slice(1);
  const arg = rest.join(' ').trim();

  switch (cmd) {
    case 'harness':
    case 'harnesses': {
      if (!viewReady(ctx, '/harness')) return true;
      const sub = (rest[0] ?? '').toLowerCase();
      if (!sub || sub === 'list') {
        void fetchJson<{ harnesses?: HarnessRow[]; machine_error?: string }>(ofConversation('/api/harnesses', ctx.currentConversation), { signal: ctx.viewSignal }).then((res) => {
          if (!currentView(ctx)) return;
          if (!res.ok) { ctx.pushSystem(tr(`/harness failed: ${res.error}`, `/harness 失败：${res.error}`)); return; }
          if (res.data?.machine_error) { ctx.pushSystem(tr(`/harness failed: ${res.data.machine_error}`, `/harness 失败：${res.data.machine_error}`)); return; }
          const items = res.data?.harnesses;
          if (!Array.isArray(items)) { ctx.pushSystem(tr('Harness list unavailable.', '无法获取 harness 列表。')); return; }
          ctx.setHarnessesList?.(items);
          if (!sub && ctx.currentConversation) {
            ctx.openPicker('harness');
            return;
          }
          if (!items.length) { ctx.pushSystem(tr('No external harnesses detected.', '未检测到外部 harness。')); return; }
          const rows = items.map((h) => [
            h.id,
            h.installed ? tr('installed', '已安装') : tr('missing', '未安装'),
            signInState(h),
            h.permissionPreset ?? '-',
            h.version ?? '-',
          ]);
          ctx.pushSystem([tr('Harnesses:', 'Harness：'), ...formatTableLines(rows)].join('\n'));
        });
        return true;
      }
      if (sub === 'check') {
        if (!rest[1]) { ctx.pushSystem(tr('Use /harness check <id>; /harness list shows the ids.', '用 /harness check <id> 检查；/harness list 可查看 ID。')); return true; }
        ctx.pushSystem(tr(`Asking ${rest[1]}…`, `正在询问 ${rest[1]}…`));
        checkHarness(ctx, rest[1], true);
        return true;
      }
      if (sub === 'import') {
        if (!rest[1]) { ctx.pushSystem(tr('Use /harness import <id> to list the conversations an ACP agent keeps itself.', '用 /harness import <id> 列出 ACP Agent 自己保存的对话。')); return true; }
        ctx.pushSystem(rest[2] ? tr(`Importing from ${rest[1]}…`, `正在从 ${rest[1]} 导入…`) : tr(`Asking ${rest[1]}…`, `正在询问 ${rest[1]}…`));
        void importConversations(ctx, rest[1], rest.slice(2));
        return true;
      }
      const sid = requireSession(ctx, cmd);
      if (!sid) return true;
      const targetHarness = ['openprogram', 'default', 'native'].includes(sub) ? 'openprogram' : rest[0]!;
      switchHarness(ctx, sid, targetHarness);
      return true;
    }

    case 'project':
    case 'projects': {
      const sub = (rest[0] ?? '').toLowerCase();
      if (!sub || sub === 'list') {
        requestControl(ctx, '/project list', {
          action: 'list_projects', session_id: ctx.currentConversation,
        }, data => {
          if (data.status !== 'ready' || !Array.isArray(data.projects)) {
            ctx.pushSystem(tr('/project failed: project list unavailable.', '/project 失败：无法获取项目列表。'));
            return;
          }
          const rows = data.projects as ProjectRow[];
          ctx.setProjectsList?.(rows);
          const visible = rows.filter(p => !p.hidden);
          if (!visible.length) { ctx.pushSystem(tr('No projects.', '没有项目。')); return; }
          if (!sub && ctx.currentConversation) { ctx.openPicker('project'); return; }
          const lines = formatTableLines(visible.map(p => [
            p.id === data.current_project_id ? `* ${p.id}` : `  ${p.id}`, p.name, p.path ?? '-',
          ]));
          ctx.pushSystem([tr('Projects:', '项目：'), ...lines].join('\n'));
        });
        return true;
      }
      const sid = requireSession(ctx, cmd);
      if (!sid) return true;
      const targetId = sub === 'move' ? rest[1] : rest[0];
      if (!targetId) { ctx.pushSystem(tr('Usage: /project move <project_id>', '用法：/project move <project_id>')); return true; }
      moveProject(ctx, sid, targetId);
      return true;
    }

    case 'branch':
    case 'branches': {
      const sid = requireSession(ctx, cmd);
      if (!sid) return true;
      const sub = (rest[0] ?? '').toLowerCase();
      if (!sub || sub === 'list') {
        requestControl(ctx, '/branch list', {
          action: 'list_branches', session_id: sid, include_graph: false,
        }, data => {
          if (!Array.isArray(data.branches)) { ctx.pushSystem(tr('Branch list unavailable.', '无法获取分支列表。')); return; }
          if (!data.branches.length) { ctx.pushSystem(tr('No branches.', '没有分支。')); return; }
          ctx.setBranchesList?.(data.branches as BranchRow[]);
          ctx.openPicker('branch');
        });
        return true;
      }
      if (sub === 'checkout' && rest[1]) {
        checkoutBranch(ctx, sid, rest[1]);
        return true;
      }
      if (sub === 'rename') {
        const name = rest.slice(1).join(' ').trim();
        if (!name && cmd === 'branches') { ctx.pushSystem(tr('Usage: /branches rename <name>', '用法：/branches rename <name>')); return true; }
        requestControl(ctx, '/branch rename', name
          ? { action: 'rename_branch', session_id: sid, name }
          : { action: 'auto_name_branch', session_id: sid },
        data => ctx.pushSystem(data.ok === true && data.name
          ? tr(`Renamed current branch → ${data.name}`, `当前分支已重命名为 ${data.name}`) : tr('/branch rename unconfirmed.', '/branch rename 未得到确认。')));
        return true;
      }
      if (sub === 'delete') {
        const sent = requestControl(ctx, '/branch delete', {
          action: 'delete_branch', session_id: sid, head_msg_id: rest[1],
        }, data => {
          const outcome = branchDeletedOutcome(data);
          ctx.pushSystem(outcome.text);
          ctx.finishCheckout?.(outcome.reload ? 'switched' : 'unchanged');
        }, cause => ctx.finishCheckout?.(cause));
        if (sent) ctx.startCheckout?.();
        return true;
      }
      ctx.pushSystem(tr('Usage: /branches [list | checkout <msg_id> | rename <name> | delete [head_msg_id]]', '用法：/branches [list | checkout <msg_id> | rename <name> | delete [head_msg_id]]'));
      return true;
    }

    case 'worktree':
    case 'worktrees': {
      const sub = (rest[0] ?? '').toLowerCase();
      if (!sub || sub === 'list') {
        requestControl(ctx, '/worktree list', {
          action: 'list_worktrees', session_id: ctx.currentConversation ?? null,
        }, data => {
          if (!Array.isArray(data.worktrees)) { ctx.pushSystem(tr('Worktree list unavailable.', '无法获取 worktree 列表。')); return; }
          const items = data.worktrees as Array<Record<string, unknown>>;
          if (!items.length) { ctx.pushSystem(tr('No worktrees.', '没有 worktree。')); return; }
          const lines = formatTableLines(items.map(w => [
            String(w.id ?? '?'), String(w.status ?? '?'), String(w.branch_name ?? '-'), String(w.worktree_path ?? '-'),
          ]));
          ctx.pushSystem([tr('Worktrees:', 'Worktree：'), ...lines].join('\n'));
        });
        return true;
      }
      const targetId = rest[1];
      if (targetId && (sub === 'keep' || sub === 'discard' || sub === 'merge')) {
        const action = `${sub}_worktree` as const;
        requestControl(ctx, `/worktree ${sub}`, { action, worktree_id: targetId }, data => {
          const expected = { keep: 'kept', discard: 'discarded', merge: 'merged' }[sub];
          ctx.pushSystem(data.status === expected ? tr(`Worktree ${targetId}: ${data.status}.`, `Worktree ${targetId}：${data.status}。`)
            : tr(`/worktree ${sub} unconfirmed: ${data.status ?? tr('missing status', '缺少状态')}.`, `/worktree ${sub} 未得到确认：${data.status ?? tr('missing status', '缺少状态')}。`));
        });
        return true;
      }
      ctx.pushSystem(tr('Usage: /worktree [list | keep <id> | discard <id> | merge <id>]', '用法：/worktree [list | keep <id> | discard <id> | merge <id>]'));
      return true;
    }

    case 'goal': {
      const verb = rest[0]?.toLowerCase() ?? 'status';
      const value = trimmed.slice(cmd.length + 1).trim().slice(rest[0]?.length ?? 0).trim();
      if (!(value ? goalWithArgs : goalControls).has(verb)) {
        ctx.pushSystem(goalUsage());
        return true;
      }
      const action = verb === 'set' ? '--set' : verb;
      const objective = action === '--set' || action === 'persistent';
      if (!ctx.currentConversation && !objective) {
        ctx.pushSystem(verb === 'help'
          ? tr('/goal set <objective> or /goal persistent [24h] <objective> starts a Goal. Open a conversation to use /goal status, pause, resume, stop, cancel, edit, budget, deadline, wake or verify.', '/goal set <objective> 或 /goal persistent [24h] <objective> 开始一个目标。打开对话后可使用 /goal status、pause、resume、stop、cancel、edit、budget、deadline、wake 或 verify。')
          : tr('No goal set. /goal set <objective> to set one.', '尚未设置目标。用 /goal set <objective> 设置。'));
        return true;
      }
      ctx.submitGoal(`/goal ${action}${value ? ' ' + value : ''}`, objective || verb === 'resume');
      return true;
    }

    case 'rename': {
      const sid = requireSession(ctx, cmd);
      if (!sid) return true;
      if (!arg) { ctx.pushSystem(tr('Usage: /rename <title>', '用法：/rename <title>')); return true; }
      requestControl(ctx, '/rename', { action: 'rename_session', session_id: sid, title: arg }, data => {
        if (data.status !== 'ok' || !data.title) { ctx.pushSystem(tr(`/rename failed: ${data.status || tr('missing title', '缺少标题')}`, `/rename 失败：${data.status || tr('missing title', '缺少标题')}`)); return; }
        ctx.setConversationTitle?.(data.title);
        ctx.pushSystem(tr(`Renamed session -> "${data.title}".`, `对话已重命名为“${data.title}”。`));
      });
      return true;
    }

    case 'delete': {
      const target = rest[0] || ctx.currentConversation;
      if (!target) { ctx.pushSystem(tr('Usage: /delete [session_id]', '用法：/delete [session_id]')); return true; }
      requestControl(ctx, '/delete', { action: 'delete_session', session_id: target }, data => {
        if (data.error_code === 'disk_full') {
          ctx.pushSystem(tr('The disk is full and this conversation is in use, so it was not deleted. Clear something with /storage, then try again.',
            '磁盘已满，且该对话正在使用，因此没有删除。请先用 /storage 清理一些内容，再试一次。'));
          return;
        }
        if (data.status !== 'deleted') { ctx.pushSystem(tr(`/delete failed for session ${target}.`, `对话 ${target} 的 /delete 失败。`)); return; }
        if (target === ctx.currentConversation) ctx.resetConversation?.();
        ctx.pushSystem(tr(`Deleted session ${target}.`, `已删除对话 ${target}。`));
      });
      return true;
    }

    case 'usage':
    case 'cost': {
      const days = rest[0] ? Number(rest[0]) : undefined;
      const qs = days && Number.isFinite(days) && days > 0
        ? `?since=${Math.floor(Date.now() / 1000 - days * 86400)}`
        : '';
      void fetchJson<Record<string, unknown>>(`/api/usage/summary${qs}`).then((res) => {
        if (!res.ok) { ctx.pushSystem(tr(`/${cmd} failed: ${res.error}`, `/${cmd} 失败：${res.error}`)); return; }
        if (!res.data?.totals || !Array.isArray(res.data.by_model)) { ctx.pushSystem(tr('Usage summary unavailable.', '无法获取用量摘要。')); return; }
        const totals = res.data.totals as Record<string, unknown>;
        const models = (res.data.by_model as Array<Record<string, unknown>>).slice(0, 5);
        const unpriced = Number(totals.unpriced_events ?? 0);
        const unknown = Number(totals.unknown_cost_events ?? 0);
        const incomplete = totals.cost_known === false && totals.unpriced_events == null;
        const billed = usagePrice(totals.billed_cost, unpriced > 0 || incomplete);
        const included = usagePrice(totals.included_cost, unknown > unpriced || incomplete);
        const lines = [
          tr(`Usage${days ? tr(` (last ${days}d)`, `（最近 ${days} 天）`) : ''}: ${countText(tr, Number(totals.total_tokens ?? 0))} tokens (${String(totals.events ?? 0)} calls)`, `用量${days ? tr(` (last ${days}d)`, `（最近 ${days} 天）`) : ''}：${countText(tr, Number(totals.total_tokens ?? 0))} 个 token（${String(totals.events ?? 0)} 次调用）`),
          tr(`Billed: ${billed}  Included list: ${included}`, `计费：${billed}  套餐内目录价：${included}`),
        ];
        if (models.length) {
          lines.push(
            ...formatTableLines(
              models.map((m) => [
                `${String(m.provider ?? '')}/${String(m.model ?? '')}`,
                `${countText(tr, Number(m.total_tokens ?? 0))} tok`,
                m.included ? tr('Included', '套餐内') : usagePrice(m.cost, Number(m.unpriced_events ?? 0) > 0),
              ]),
            ),
          );
        }
        ctx.pushSystem(lines.join('\n'));
      });
      return true;
    }

    case 'models': {
      if (rest[0] === 'pick') {
        ctx.openPicker('model');
        return true;
      }
      const filter = (rest[0] ?? '').toLowerCase();
      requestStatus(ctx, '/models', '/api/models/enabled', data => {
        const rows = modelRows(data, filter);
        if (!rows) return null;
        return rows.length ? [tr('Enabled models:', '已启用的模型：'), ...formatTableLines(rows)].join('\n') : tr('No enabled models matched.', '没有匹配的已启用模型。');
      });
      return true;
    }

    case 'scheduler': {
      const sub = (rest[0] ?? '').toLowerCase();
      const ofEvents = (EVENT_VERBS as readonly string[]).includes(sub);
      if (sub === 'enable' || sub === 'disable' || ofEvents) {
        const id = rest[1];
        if (rest.length !== 2 || !id || !/^[a-z0-9_-]+$/i.test(id)) {
          ctx.pushSystem(tr(`Usage: /scheduler ${ofEvents ? 'events|check|run' : 'enable|disable'} <id>`, `用法：/scheduler ${ofEvents ? 'events|check|run' : 'enable|disable'} <id>`));
          return true;
        }
        if (ofEvents) {
          void eventTaskCommand(sub as EventVerb, id, ctx.pushSystem);
          return true;
        }
        const enabled = sub === 'enable';
        requestStatus(ctx, '/scheduler ' + sub, '/api/scheduler/tasks/' + encodeURIComponent(id),
          data => taskChange(data, id, enabled), { method: 'PATCH', body: { enabled }, check: '/scheduler list' });
        return true;
      }
      requestStatus(ctx, '/scheduler', '/api/scheduler/tasks', data => {
        const rows = taskRows(data);
        if (!rows) return null;
        return rows.length ? [tr('Scheduled tasks:', '定时任务：'), ...formatTableLines(rows)].join('\n') : tr('No scheduled tasks.', '没有定时任务。');
      });
      return true;
    }

    case 'gateway': {
      const quotas = rest[0]?.toLowerCase() === 'quotas';
      const route = quotas ? 'quotas' : 'statusline?format=json';
      requestStatus(ctx, '/gateway', '/gateway/openai/v1/openprogram/' + route, quotas ? gatewayQuotas : gatewayStatus);
      return true;
    }

    case 'remote-access': {
      const target = rest[0]?.toLowerCase();
      if (target === 'lan' || target === 'anywhere') {
        if (rest.length !== 2 || !['on', 'off'].includes(rest[1]!)) {
          ctx.pushSystem(tr('Usage: /remote-access lan|anywhere on|off', '用法：/remote-access lan|anywhere on|off'));
          return true;
        }
        const on = rest[1] === 'on';
        requestStatus(ctx, '/remote-access ' + target, '/api/auth/remote-access',
          data => remoteStatus(data, { target, on }), { method: 'PUT', body: { [target]: on }, check: '/remote-access status' });
      } else {
        requestStatus(ctx, '/remote-access', '/api/auth/remote-access', remoteStatus);
      }
      return true;
    }

    case 'voice': {
      requestStatus(ctx, '/voice', '/api/voice/status', voiceStatus);
      return true;
    }

    case 'redaction': {
      redactionCommand(ctx.currentConversation, rest, ctx.pushSystem);
      return true;
    }

    case 'machines': {
      requestControl(ctx, '/machines', { action: 'list_machines' }, data => {
        if (!Array.isArray(data.items)) { ctx.pushSystem(tr('Machine list unavailable.', '无法获取电脑列表。')); return; }
        const items = data.items.filter(m => m.id !== 'local');
        if (!items.length) { ctx.pushSystem(tr('No remote machines configured (local only).', '未配置远程电脑（仅本机）。')); return; }
        const lines = formatTableLines(items.map(m => [
          String(m.id ?? '?'),
          String(m.name ?? '-'),
          m.enabled === false ? tr('disabled', '已停用') : tr('enabled', '已启用'),
          String((m.connection as { kind?: string } | undefined)?.kind ?? '-'),
          String((m.status as { state?: string } | undefined)?.state ?? '-'),
        ]));
        ctx.pushSystem([tr('Machines:', '电脑：'), ...lines].join('\n'));
      });
      return true;
    }

    case 'sandbox': {
      const sid = requireSession(ctx, cmd);
      if (!sid) return true;
      const sub = (rest[0] ?? '').toLowerCase();
      if (rest.length > 1 || !['', 'on', 'off', 'reset'].includes(sub)) {
        ctx.pushSystem(tr('Usage: /sandbox [on | off | reset]', '用法：/sandbox [on | off | reset]'));
        return true;
      }
      requestControl(ctx, '/sandbox', {
        action: 'set_sandbox', session_id: sid, branch_id: ctx.branchId || undefined,
        ...(sub ? { sandbox_enabled: sub === 'reset' ? null : sub === 'on' } : {}),
      }, data => {
        if (typeof data.sandbox !== 'boolean') { ctx.pushSystem(tr('/sandbox unconfirmed.', '/sandbox 未得到确认。')); return; }
        const source = data.sandbox_source ? ` (${data.sandbox_source})` : '';
        const unavailable = data.sandbox_available === false ?
          tr(` — unavailable: ${data.sandbox_unavailable_reason || tr('no runtime', '没有运行时')}`, ` — 不可用：${data.sandbox_unavailable_reason || tr('no runtime', '没有运行时')}`) : '';
        const limits = data.sandbox && data.sandbox_limits_writing_only ?
          tr(' — limits writing only; reading and the network are open', ' — 只限制写入；读取和网络不受限制') : '';
        ctx.pushSystem(tr(`Sandbox: ${data.sandbox ? 'on' : 'off'}${source}${unavailable}${limits}`, `沙箱：${data.sandbox ? 'on' : 'off'}${source}${unavailable}${limits}`));
      });
      return true;
    }

    default:
      return false;
  }
}
