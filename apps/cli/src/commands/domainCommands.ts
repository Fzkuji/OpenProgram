import { currentView, requestControl, viewReady, type ControlContext } from './controlRequests.js';
import { branchDeletedOutcome } from '../screens/repl/wsHandlers/branchDeleted.js';
import type { BranchRow, HarnessRow, PickerKind, ProjectRow } from '../screens/repl/types.js';
import { backendBase, backendFetch } from '../utils/backend.js';
import { redactionCommand } from './redactionCommand.js';
import {
  gatewayQuotas, gatewayStatus, httpError, modelRows, remoteStatus, taskChange, taskRows, voiceStatus,
} from './workerResponses.js';

/** Slash commands safe or needed mid-turn so they run immediately instead of waiting in the queue. */
export const URGENT_SLASH_COMMANDS: ReadonlySet<string> = new Set([
  'steer',
  'goal',
  'jobs',
  'permissions',
  'btw',
  'continue',
  'running',
  'preview',
  'pr',
  'mcp',
  'backup',
  'usage',
  'cost',
  'session',
  'branch',
  'branches',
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
      return { ok: false, error: 'invalid Worker response', uncertain: true };
    }
    return { ok: true, data: body as T };
  } catch {
    return { ok: false, error: signal.aborted ? 'request timed out' : 'connection failed', uncertain: true };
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
    const reason = res.ok ? 'invalid Worker response' : res.error;
    if (!change) ctx.pushSystem(`${command} failed (${reason}).`);
    else if (!res.ok && !res.uncertain) ctx.pushSystem(`${command} rejected (${reason}).`);
    else ctx.pushSystem(`${command} unconfirmed (${reason}). Check ${change.check} before retrying.`);
  });
}

function formatTableLines(rows: string[][]): string[] {
  if (!rows.length) return [];
  const cols = Math.max(...rows.map((r) => r.length));
  const widths = Array.from({ length: cols }, (_, c) =>
    Math.max(...rows.map((r) => (r[c] ?? '').length)),
  );
  return rows.map((r) =>
    r.map((cell, i) => (i === cols - 1 ? cell : cell.padEnd(widths[i]!))).join('  ').trimEnd(),
  );
}

function requireSession(ctx: ControlContext, cmd: string): string | null {
  if (ctx.currentConversation) return ctx.currentConversation;
  ctx.pushSystem(`/${cmd} needs an active conversation.`);
  return null;
}

function moveProject(ctx: SessionPickerContext, sid: string, projectId: string): void {
  requestControl(ctx, '/project move', {
    action: 'move_session_to_project', session_id: sid, project_id: projectId,
  }, data => {
    if (data.ok !== true) { ctx.pushSystem('/project move unconfirmed.'); return; }
    ctx.pushSystem(`Moved session ${sid} -> project ${projectId}.`);
  });
}

/** An ACP agent's sign-in is known once it was asked or a turn ran in it. */
export function signInState(harness: HarnessRow): string {
  if (harness.error === 'this_computer_only') return 'this computer only';
  if (harness.error === 'unreachable') return 'no answer';
  if (harness.missingEnv?.length) return `no value for ${harness.missingEnv.join(', ')}`;
  if (harness.checkError) return 'did not start';
  if (!harness.signedIn) return 'signed-out';
  return harness.signIn?.state === 'unknown' ? 'sign-in unknown' : 'signed-in';
}

/** The agents are those of the machine the conversation's project is on. */
function ofConversation(path: string, sessionId?: string): string {
  return sessionId ? `${path}?session_id=${encodeURIComponent(sessionId)}` : path;
}

/** What to run to install an agent or sign in, on the machine it was looked for on. */
function setupSteps(harness: HarnessRow): string[] {
  const { setup } = harness;
  if (!setup) return [];
  const then = setup.then ? ` and enter ${setup.then}` : '';
  return [
    ...(setup.connect ? [`  Open a terminal there: ${setup.connect}`] : []),
    ...(harness.installed ? [] : [`  Install: ${setup.install || `see ${setup.url ?? 'its documentation'}`}`]),
    ...(harness.signedIn || !setup.signIn ? [] : [`  Sign in: ${setup.signIn}${then}`]),
    `  Then: /harness check ${harness.id}`,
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
    if (!res.ok) { if (asked) ctx.pushSystem(`/harness check failed: ${res.error}`); return; }
    const found = res.data?.harness;
    if (!found) return;
    const label = found.label || found.id;
    if (found.error === 'this_computer_only') {
      if (asked) ctx.pushSystem(`${label} runs on this computer only, and this conversation's project is on another machine.`);
      return;
    }
    if (found.missingEnv?.length) {
      ctx.pushSystem(`${label} has no value for ${found.missingEnv.join(', ')} on this computer. Enter it in the web interface under Settings, Third-Party Clients, or run \`openprogram harnesses edit ${found.id} --env ${found.missingEnv[0]}=VALUE\`.`);
      return;
    }
    if (found.checkError || found.error === 'unreachable') {
      ctx.pushSystem(found.checkError || found.detail || 'The machine of this conversation does not answer.');
      return;
    }
    if (!found.installed) {
      if (asked) {
        ctx.pushSystem(found.id.startsWith('acp-') && !found.setup?.machine
          ? `The command of ${label} was not found on this computer. Install it, or change the command with \`openprogram harnesses edit ${found.id} --command ...\`.`
          : [`${label} is not installed on ${found.setup?.machine || 'this computer'}.`, ...setupSteps(found)].join('\n'));
      }
      return;
    }
    if (!found.signedIn && found.setup) {
      const where = found.setup.machine ? ` on ${found.setup.machine}` : '';
      ctx.pushSystem([`${label} is not signed in${where}.`, ...setupSteps(found)].join('\n'));
      return;
    }
    if (!found.signedIn) {
      const how = found.signIn?.command
        ? ` Run \`${found.signIn.command}\` in a terminal${found.signIn.then ? ` and enter ${found.signIn.then}` : ''}, then /harness check ${found.id}.`
        : ' Sign in with its own command.';
      ctx.pushSystem(`${label} is not signed in.${how}`);
      return;
    }
    if (asked) {
      ctx.pushSystem(`${label}: ${signInState(found)}. Models: ${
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
  if ('error' in listed) { say(`/harness import failed: ${listed.error}`); return; }
  const rows = listed.data.candidates;
  const open = rows.filter(row => row.state === 'new' || row.state === 'updated');
  // Read before, by an agent that gives no time: only an import tells whether they went on.
  const unchecked = rows.filter(row => row.state === 'unchecked');
  if (!ids.length) {
    const again = unchecked.length
      ? `The agent does not say when its conversations were last active. /harness import ${id} all reads the ${unchecked.length} that were read before again, and adds what is new.`
      : '';
    if (!open.length && again) { say(again); return; }
    if (!open.length) { say(rows.length ? 'Its conversations are all here already.' : 'No conversations found on this computer.'); return; }
    const shown = open.slice(0, 20).map(row => [
      row.source_id, row.state, row.updated_at ? new Date(row.updated_at * 1000).toLocaleDateString() : '-', row.title,
    ]);
    say([
      `${open.length} to import:`, ...formatTableLines(shown),
      ...(open.length > shown.length ? [`… and ${open.length - shown.length} more`] : []),
      `Import them with /harness import ${id} all, or /harness import ${id} <session id>.`,
      ...(again ? [again] : []),
    ].join('\n'));
    return;
  }
  const wanted = ids[0] === 'all' ? [...open, ...unchecked].map(row => row.source_id) : ids;
  const unknown = ids[0] === 'all' ? [] : ids.filter(one => !rows.some(row => row.source_id === one));
  if (unknown.length) { say(`Not one of its conversations: ${unknown.join(', ')}`); return; }
  if (!wanted.length) { say('Nothing new to import.'); return; }
  let done = 0; let failed = 0;
  for (let at = 0; at < wanted.length; at += 4) {
    const reply = await agentAnswer<{ results: { status: string }[] }>(`${url}/import`, { ids: wanted.slice(at, at + 4) });
    if ('error' in reply) { say(`Imported ${done}, then stopped: ${reply.error}`); return; }
    for (const { status } of reply.data.results) {
      if (status === 'created' || status === 'appended') done += 1;
      if (status === 'failed') failed += 1;
    }
  }
  say(`Imported ${done} conversation${done === 1 ? '' : 's'}${failed ? `; ${failed} could not be read` : ''}. /resume opens them.`);
}

/** Why an agent's conversations could not be read, by the Worker's code. */
const HISTORY_ERRORS: Record<string, string> = {
  not_supported: 'the agent does not list its conversations to other programs.',
  not_signed_in: 'the agent is not signed in; /harness check says how to.',
  not_installed: 'the agent is not installed on this computer.',
  unknown_harness: 'not an ACP agent; /harness list shows the ids.',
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
    return { error: 'connection failed' };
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
      else ctx.pushSystem(`/harness failed: ${res.error}`);
    } else {
      const data = res.data;
      const confirmed = data?.unchanged === true || (data?.switched === true
        && (!ctx.branchId || data.branch_id === ctx.branchId)
        && !!data.chat && (data.chat.harness ?? 'openprogram') === harness);
      if (data?.session_id !== sid || !confirmed) ctx.pushSystem('/harness unconfirmed. Check the session settings.');
      else {
        ctx.pushSystem(`Harness set to ${harness}.`);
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
    ctx.pushSystem(`Checking out ${head}…`);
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
  if (typeof value !== 'number' || !Number.isFinite(value)) return 'unknown';
  const price = `$${value.toFixed(4)}`;
  if (!unknown) return price;
  return value > 0 ? `unknown (priced subtotal ${price})` : 'unknown';
}

// The Worker accepts free-text objectives. Ink previously accepted only
// controls, so an unknown verb here must never silently start a Goal.
const goalControls = new Set(['status', 'help', 'pause', 'resume', 'wake', 'verify', 'cancel', 'clear', 'off', 'stop']);
const goalWithArgs = new Set(['edit', 'budget', 'deadline', 'persistent', 'set', '--set']);
const goalUsage = 'Use /goal set <objective> to start a Goal or /goal help for controls.';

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
          if (!res.ok) { ctx.pushSystem(`/harness failed: ${res.error}`); return; }
          if (res.data?.machine_error) { ctx.pushSystem(`/harness failed: ${res.data.machine_error}`); return; }
          const items = res.data?.harnesses;
          if (!Array.isArray(items)) { ctx.pushSystem('Harness list unavailable.'); return; }
          ctx.setHarnessesList?.(items);
          if (!sub && ctx.currentConversation) {
            ctx.openPicker('harness');
            return;
          }
          if (!items.length) { ctx.pushSystem('No external harnesses detected.'); return; }
          const rows = items.map((h) => [
            h.id,
            h.installed ? 'installed' : 'missing',
            signInState(h),
            h.permissionPreset ?? '-',
            h.version ?? '-',
          ]);
          ctx.pushSystem(['Harnesses:', ...formatTableLines(rows)].join('\n'));
        });
        return true;
      }
      if (sub === 'check') {
        if (!rest[1]) { ctx.pushSystem('Use /harness check <id>; /harness list shows the ids.'); return true; }
        ctx.pushSystem(`Asking ${rest[1]}…`);
        checkHarness(ctx, rest[1], true);
        return true;
      }
      if (sub === 'import') {
        if (!rest[1]) { ctx.pushSystem('Use /harness import <id> to list the conversations an ACP agent keeps itself.'); return true; }
        ctx.pushSystem(rest[2] ? `Importing from ${rest[1]}…` : `Asking ${rest[1]}…`);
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
            ctx.pushSystem('/project failed: project list unavailable.');
            return;
          }
          const rows = data.projects as ProjectRow[];
          ctx.setProjectsList?.(rows);
          const visible = rows.filter(p => !p.hidden);
          if (!visible.length) { ctx.pushSystem('No projects.'); return; }
          if (!sub && ctx.currentConversation) { ctx.openPicker('project'); return; }
          const lines = formatTableLines(visible.map(p => [
            p.id === data.current_project_id ? `* ${p.id}` : `  ${p.id}`, p.name, p.path ?? '-',
          ]));
          ctx.pushSystem(['Projects:', ...lines].join('\n'));
        });
        return true;
      }
      const sid = requireSession(ctx, cmd);
      if (!sid) return true;
      const targetId = sub === 'move' ? rest[1] : rest[0];
      if (!targetId) { ctx.pushSystem('Usage: /project move <project_id>'); return true; }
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
          if (!Array.isArray(data.branches)) { ctx.pushSystem('Branch list unavailable.'); return; }
          if (!data.branches.length) { ctx.pushSystem('No branches.'); return; }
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
        if (!name && cmd === 'branches') { ctx.pushSystem('Usage: /branches rename <name>'); return true; }
        requestControl(ctx, '/branch rename', name
          ? { action: 'rename_branch', session_id: sid, name }
          : { action: 'auto_name_branch', session_id: sid },
        data => ctx.pushSystem(data.ok === true && data.name
          ? `Renamed current branch → ${data.name}` : '/branch rename unconfirmed.'));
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
      ctx.pushSystem('Usage: /branches [list | checkout <msg_id> | rename <name> | delete [head_msg_id]]');
      return true;
    }

    case 'worktree':
    case 'worktrees': {
      const sub = (rest[0] ?? '').toLowerCase();
      if (!sub || sub === 'list') {
        requestControl(ctx, '/worktree list', {
          action: 'list_worktrees', session_id: ctx.currentConversation ?? null,
        }, data => {
          if (!Array.isArray(data.worktrees)) { ctx.pushSystem('Worktree list unavailable.'); return; }
          const items = data.worktrees as Array<Record<string, unknown>>;
          if (!items.length) { ctx.pushSystem('No worktrees.'); return; }
          const lines = formatTableLines(items.map(w => [
            String(w.id ?? '?'), String(w.status ?? '?'), String(w.branch_name ?? '-'), String(w.worktree_path ?? '-'),
          ]));
          ctx.pushSystem(['Worktrees:', ...lines].join('\n'));
        });
        return true;
      }
      const targetId = rest[1];
      if (targetId && (sub === 'keep' || sub === 'discard' || sub === 'merge')) {
        const action = `${sub}_worktree` as const;
        requestControl(ctx, `/worktree ${sub}`, { action, worktree_id: targetId }, data => {
          const expected = { keep: 'kept', discard: 'discarded', merge: 'merged' }[sub];
          ctx.pushSystem(data.status === expected ? `Worktree ${targetId}: ${data.status}.`
            : `/worktree ${sub} unconfirmed: ${data.status ?? 'missing status'}.`);
        });
        return true;
      }
      ctx.pushSystem('Usage: /worktree [list | keep <id> | discard <id> | merge <id>]');
      return true;
    }

    case 'goal': {
      const verb = rest[0]?.toLowerCase() ?? 'status';
      const value = trimmed.slice(cmd.length + 1).trim().slice(rest[0]?.length ?? 0).trim();
      if (!(value ? goalWithArgs : goalControls).has(verb)) {
        ctx.pushSystem(goalUsage);
        return true;
      }
      const action = verb === 'set' ? '--set' : verb;
      const objective = action === '--set' || action === 'persistent';
      if (!ctx.currentConversation && !objective) {
        ctx.pushSystem(verb === 'help'
          ? '/goal set <objective> or /goal persistent [24h] <objective> starts a Goal. Open a conversation to use /goal status, pause, resume, stop, cancel, edit, budget, deadline, wake or verify.'
          : 'No goal set. /goal set <objective> to set one.');
        return true;
      }
      ctx.submitGoal(`/goal ${action}${value ? ' ' + value : ''}`, objective || verb === 'resume');
      return true;
    }

    case 'rename': {
      const sid = requireSession(ctx, cmd);
      if (!sid) return true;
      if (!arg) { ctx.pushSystem('Usage: /rename <title>'); return true; }
      requestControl(ctx, '/rename', { action: 'rename_session', session_id: sid, title: arg }, data => {
        if (data.status !== 'ok' || !data.title) { ctx.pushSystem(`/rename failed: ${data.status || 'missing title'}`); return; }
        ctx.setConversationTitle?.(data.title);
        ctx.pushSystem(`Renamed session -> "${data.title}".`);
      });
      return true;
    }

    case 'delete': {
      const target = rest[0] || ctx.currentConversation;
      if (!target) { ctx.pushSystem('Usage: /delete [session_id]'); return true; }
      requestControl(ctx, '/delete', { action: 'delete_session', session_id: target }, data => {
        if (data.status !== 'deleted') { ctx.pushSystem(`/delete failed for session ${target}.`); return; }
        if (target === ctx.currentConversation) ctx.resetConversation?.();
        ctx.pushSystem(`Deleted session ${target}.`);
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
        if (!res.ok) { ctx.pushSystem(`/${cmd} failed: ${res.error}`); return; }
        if (!res.data?.totals || !Array.isArray(res.data.by_model)) { ctx.pushSystem('Usage summary unavailable.'); return; }
        const totals = res.data.totals as Record<string, unknown>;
        const models = (res.data.by_model as Array<Record<string, unknown>>).slice(0, 5);
        const unpriced = Number(totals.unpriced_events ?? 0);
        const unknown = Number(totals.unknown_cost_events ?? 0);
        const incomplete = totals.cost_known === false && totals.unpriced_events == null;
        const billed = usagePrice(totals.billed_cost, unpriced > 0 || incomplete);
        const included = usagePrice(totals.included_cost, unknown > unpriced || incomplete);
        const lines = [
          `Usage${days ? ` (last ${days}d)` : ''}: ${Number(totals.total_tokens ?? 0).toLocaleString('en-US')} tokens (${String(totals.events ?? 0)} calls)`,
          `Billed: ${billed}  Included list: ${included}`,
        ];
        if (models.length) {
          lines.push(
            ...formatTableLines(
              models.map((m) => [
                `${String(m.provider ?? '')}/${String(m.model ?? '')}`,
                `${Number(m.total_tokens ?? 0).toLocaleString('en-US')} tok`,
                m.included ? 'Included' : usagePrice(m.cost, Number(m.unpriced_events ?? 0) > 0),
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
        return rows.length ? ['Enabled models:', ...formatTableLines(rows)].join('\n') : 'No enabled models matched.';
      });
      return true;
    }

    case 'scheduler': {
      const sub = (rest[0] ?? '').toLowerCase();
      if (sub === 'enable' || sub === 'disable') {
        const id = rest[1];
        if (rest.length !== 2 || !id || !/^[a-z0-9_-]+$/i.test(id)) {
          ctx.pushSystem('Usage: /scheduler enable|disable <id>');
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
        return rows.length ? ['Scheduled tasks:', ...formatTableLines(rows)].join('\n') : 'No scheduled tasks.';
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
          ctx.pushSystem('Usage: /remote-access lan|anywhere on|off');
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
        if (!Array.isArray(data.items)) { ctx.pushSystem('Machine list unavailable.'); return; }
        const items = data.items.filter(m => m.id !== 'local');
        if (!items.length) { ctx.pushSystem('No remote machines configured (local only).'); return; }
        const lines = formatTableLines(items.map(m => [
          String(m.id ?? '?'),
          String(m.name ?? '-'),
          m.enabled === false ? 'disabled' : 'enabled',
          String((m.connection as { kind?: string } | undefined)?.kind ?? '-'),
          String((m.status as { state?: string } | undefined)?.state ?? '-'),
        ]));
        ctx.pushSystem(['Machines:', ...lines].join('\n'));
      });
      return true;
    }

    case 'sandbox': {
      const sid = requireSession(ctx, cmd);
      if (!sid) return true;
      const sub = (rest[0] ?? '').toLowerCase();
      if (rest.length > 1 || !['', 'on', 'off', 'reset'].includes(sub)) {
        ctx.pushSystem('Usage: /sandbox [on | off | reset]');
        return true;
      }
      requestControl(ctx, '/sandbox', {
        action: 'set_sandbox', session_id: sid, branch_id: ctx.branchId || undefined,
        ...(sub ? { sandbox_enabled: sub === 'reset' ? null : sub === 'on' } : {}),
      }, data => {
        if (typeof data.sandbox !== 'boolean') { ctx.pushSystem('/sandbox unconfirmed.'); return; }
        const source = data.sandbox_source ? ` (${data.sandbox_source})` : '';
        const unavailable = data.sandbox_available === false ?
          ` — unavailable: ${data.sandbox_unavailable_reason || 'no runtime'}` : '';
        const limits = data.sandbox && data.sandbox_limits_writing_only ?
          ' — limits writing only; reading and the network are open' : '';
        ctx.pushSystem(`Sandbox: ${data.sandbox ? 'on' : 'off'}${source}${unavailable}${limits}`);
      });
      return true;
    }

    default:
      return false;
  }
}
