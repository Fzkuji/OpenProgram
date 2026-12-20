import type { BackendClient, WsEnvelope } from '../ws/client.js';
import type { HarnessRow, PickerKind, ProjectRow } from '../screens/repl/types.js';
import { backendBase, backendFetch } from '../utils/backend.js';

/** Slash commands safe or needed mid-turn so they run immediately instead of waiting in the queue. */
export const URGENT_SLASH_COMMANDS: ReadonlySet<string> = new Set([
  'steer',
  'goal',
  'jobs',
  'permissions',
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
  'models',
  'help',
  'clear',
]);

export function isUrgentSlashCommand(text: string): boolean {
  const trimmed = text.trim();
  if (!trimmed.startsWith('/')) return false;
  const cmd = trimmed.slice(1).split(/\s+/)[0]?.toLowerCase() ?? '';
  return URGENT_SLASH_COMMANDS.has(cmd);
}

export interface DomainSlashContext {
  client: BackendClient;
  pushSystem: (text: string) => void;
  openPicker: (kind: Exclude<PickerKind, null>) => void;
  currentConversation?: string;
  setConversationTitle?: (title: string | undefined) => void;
  resetConversation?: () => void;
  setHarnessesList?: (items: HarnessRow[]) => void;
  setProjectsList?: (items: ProjectRow[]) => void;
}

async function fetchJson<T>(
  path: string,
  init?: RequestInit,
): Promise<{ ok: true; data: T } | { ok: false; error: string }> {
  try {
    const resp = await backendFetch(`${backendBase()}${path}`, init);
    const body = (await resp.json().catch(() => ({}))) as Record<string, unknown>;
    if (!resp.ok) {
      const msg = (typeof body.error === 'string' && body.error)
        || (typeof body.detail === 'string' && body.detail)
        || `HTTP ${resp.status}`;
      return { ok: false, error: msg };
    }
    return { ok: true, data: body as T };
  } catch (err) {
    return { ok: false, error: err instanceof Error ? err.message : String(err) };
  }
}

function waitOnce(
  client: BackendClient,
  types: string[],
  handler: (ev: WsEnvelope) => void,
  onTimeout: () => void,
  timeoutMs = 5000,
): void {
  const wanted = new Set(types);
  let unsub: (() => void) | null = null;
  const timer = setTimeout(() => {
    unsub?.();
    onTimeout();
  }, timeoutMs);
  (timer as { unref?: () => void }).unref?.();
  unsub = client.on((ev) => {
    if (!wanted.has(ev.type)) return;
    clearTimeout(timer);
    unsub?.();
    handler(ev);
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

function requireSession(ctx: DomainSlashContext, cmd: string): string | null {
  if (ctx.currentConversation) return ctx.currentConversation;
  ctx.pushSystem(`/${cmd} needs an active conversation.`);
  return null;
}

function parseBudgetArgs(tokens: string[]): Record<string, number> {
  const patch: Record<string, number> = {};
  for (const tok of tokens) {
    const eq = tok.indexOf('=');
    if (eq <= 0) continue;
    const key = tok.slice(0, eq).toLowerCase();
    const val = Number(tok.slice(eq + 1));
    if (!Number.isFinite(val) || val <= 0) continue;
    if (key === 'tokens' || key === 'max_tokens') patch.max_tokens = Math.floor(val);
    if (key === 'elapsed' || key === 'max_elapsed_s') patch.max_elapsed_s = val;
    if (key === 'cost' || key === 'max_cost_usd') patch.max_cost_usd = val;
  }
  return patch;
}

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
      const sub = (rest[0] ?? '').toLowerCase();
      if (!sub || sub === 'list') {
        void fetchJson<{ harnesses?: HarnessRow[] }>('/api/harnesses').then((res) => {
          if (!res.ok) { ctx.pushSystem(`/harness failed: ${res.error}`); return; }
          const items = res.data.harnesses ?? [];
          ctx.setHarnessesList?.(items);
          if (!sub && items.length > 0 && ctx.currentConversation) {
            ctx.openPicker('harness');
            return;
          }
          if (!items.length) { ctx.pushSystem('No external harnesses detected.'); return; }
          const rows = items.map((h) => [
            h.id,
            h.installed ? 'installed' : 'missing',
            h.signedIn ? 'signed-in' : 'signed-out',
            h.permissionPreset ?? '-',
            h.version ?? '-',
          ]);
          ctx.pushSystem(['Harnesses:', ...formatTableLines(rows)].join('\n'));
        });
        return true;
      }
      const sid = requireSession(ctx, cmd);
      if (!sid) return true;
      const targetHarness = sub === 'openprogram' || sub === 'default' || sub === 'native' ? '' : rest[0]!;
      void fetchJson(`/api/sessions/${encodeURIComponent(sid)}/harness`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ harness: targetHarness }),
      }).then((res) => {
        if (!res.ok) ctx.pushSystem(`/harness failed: ${res.error}`);
        else ctx.pushSystem(`Harness set to ${targetHarness || 'openprogram'}.`);
      });
      return true;
    }

    case 'project':
    case 'projects': {
      const sub = (rest[0] ?? '').toLowerCase();
      if (!sub || sub === 'list') {
        waitOnce(
          ctx.client,
          ['projects_list'],
          (ev) => {
            if (ev.type !== 'projects_list') return;
            const rows = (ev.data.projects ?? []) as ProjectRow[];
            ctx.setProjectsList?.(rows);
            if (!sub) {
              ctx.openPicker('project');
              return;
            }
            const visible = rows.filter((p) => !p.hidden);
            if (!visible.length) { ctx.pushSystem('No projects.'); return; }
            const lines = formatTableLines(
              visible.map((p) => [
                p.id === ev.data.current_project_id ? `* ${p.id}` : `  ${p.id}`,
                p.name,
                p.path ?? '-',
              ]),
            );
            ctx.pushSystem(['Projects:', ...lines].join('\n'));
          },
          () => ctx.pushSystem('Timed out loading projects.'),
        );
        ctx.client.send({ action: 'list_projects', session_id: ctx.currentConversation });
        return true;
      }
      const sid = requireSession(ctx, cmd);
      if (!sid) return true;
      const targetId = sub === 'move' ? (rest[1] ?? '') : (rest[0] ?? '');
      if (!targetId) { ctx.pushSystem('Usage: /project move <project_id>'); return true; }
      ctx.client.send({ action: 'move_session_to_project', session_id: sid, project_id: targetId });
      ctx.pushSystem(`Moving session ${sid} -> project ${targetId}.`);
      return true;
    }

    case 'branches': {
      const sid = requireSession(ctx, cmd);
      if (!sid) return true;
      const sub = (rest[0] ?? '').toLowerCase();
      if (!sub || sub === 'list') {
        ctx.client.send({ action: 'list_branches', session_id: sid });
        ctx.openPicker('branch');
        return true;
      }
      if (sub === 'checkout' && rest[1]) {
        ctx.client.send({ action: 'checkout_branch', session_id: sid, head_msg_id: rest[1] });
        ctx.pushSystem(`Checking out ${rest[1]}…`);
        return true;
      }
      if (sub === 'rename') {
        const name = rest.slice(1).join(' ').trim();
        if (!name) { ctx.pushSystem('Usage: /branches rename <name>'); return true; }
        ctx.client.send({ action: 'rename_branch', session_id: sid, name });
        return true;
      }
      if (sub === 'delete') {
        ctx.client.send({
          action: 'delete_branch',
          session_id: sid,
          ...(rest[1] ? { head_msg_id: rest[1] } : {}),
        });
        return true;
      }
      ctx.pushSystem('Usage: /branches [list | checkout <msg_id> | rename <name> | delete [head_msg_id]]');
      return true;
    }

    case 'worktree':
    case 'worktrees': {
      const sub = (rest[0] ?? '').toLowerCase();
      if (!sub || sub === 'list') {
        waitOnce(
          ctx.client,
          ['worktrees_list'],
          (ev) => {
            if (ev.type !== 'worktrees_list') return;
            const items = (ev.data.worktrees ?? []) as Array<Record<string, unknown>>;
            if (!items.length) { ctx.pushSystem('No worktrees.'); return; }
            const lines = formatTableLines(
              items.map((w) => [
                String(w.id ?? '?'),
                String(w.status ?? '?'),
                String(w.branch_name ?? '-'),
                String(w.worktree_path ?? '-'),
              ]),
            );
            ctx.pushSystem(['Worktrees:', ...lines].join('\n'));
          },
          () => ctx.pushSystem('Timed out loading worktrees.'),
        );
        ctx.client.send({ action: 'list_worktrees', session_id: ctx.currentConversation ?? null });
        return true;
      }
      const targetId = rest[1] ?? '';
      if (!targetId) {
        ctx.pushSystem('Usage: /worktree [list | keep <id> | discard <id> | merge <id>]');
        return true;
      }
      if (sub === 'keep' || sub === 'discard' || sub === 'merge') {
        const action = `${sub}_worktree` as 'keep_worktree' | 'discard_worktree' | 'merge_worktree';
        const resultType = `${action}_result`;
        waitOnce(
          ctx.client,
          [resultType],
          (ev) => {
            const d = (ev as { data?: Record<string, unknown> }).data ?? {};
            if (d.error) ctx.pushSystem(`/worktree ${sub} failed: ${String(d.error)}`);
            else ctx.pushSystem(`Worktree ${String(d.worktree_id ?? targetId)}: ${String(d.status ?? sub)}.`);
          },
          () => ctx.pushSystem(`/worktree ${sub} timed out.`),
        );
        ctx.client.send({ action, worktree_id: targetId });
        return true;
      }
      ctx.pushSystem('Usage: /worktree [list | keep <id> | discard <id> | merge <id>]');
      return true;
    }

    case 'goal': {
      const sid = requireSession(ctx, cmd);
      if (!sid) return true;
      const sub = (rest[0] ?? '').toLowerCase();
      if (!sub || sub === 'status') {
        void fetchJson<Record<string, unknown>>(`/api/sessions/${encodeURIComponent(sid)}/goal`).then((res) => {
          if (!res.ok) { ctx.pushSystem(`/goal: ${res.error}`); return; }
          const g = res.data;
          const b = (g.budget as Record<string, unknown> | undefined) ?? {};
          ctx.pushSystem([
            `Goal: ${String(g.text ?? '-')}`,
            `Status: ${String(g.status ?? '-')} (${String(g.phase ?? '-')})`,
            `Budget: tokens=${String(b.max_tokens ?? '∞')}  elapsed=${String(b.max_elapsed_s ?? '∞')}s  cost=$${String(b.max_cost_usd ?? '∞')}`,
          ].join('\n'));
        });
        return true;
      }
      let payload: Record<string, unknown> | null = null;
      if (['pause', 'resume', 'stop', 'cancel', 'clear'].includes(sub)) {
        payload = { action: sub };
      } else if (sub === 'edit') {
        const prompt = rest.slice(1).join(' ').trim();
        if (!prompt) { ctx.pushSystem('Usage: /goal edit <objective>'); return true; }
        payload = { action: 'edit', prompt };
      } else if (sub === 'budget') {
        const budgetPatch = parseBudgetArgs(rest.slice(1));
        if (!Object.keys(budgetPatch).length) {
          ctx.pushSystem('Usage: /goal budget tokens=<n> elapsed=<sec> cost=<usd>');
          return true;
        }
        payload = { action: 'budget', ...budgetPatch };
      }
      if (!payload) {
        ctx.pushSystem('Usage: /goal [status | pause | resume | stop | cancel | clear | edit <text> | budget ...]');
        return true;
      }
      void fetchJson<Record<string, unknown>>(`/api/sessions/${encodeURIComponent(sid)}/goal`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      }).then((res) => {
        if (!res.ok) ctx.pushSystem(`/goal ${sub} failed: ${res.error}`);
        else ctx.pushSystem(`Goal ${sub}: status=${String(res.data.status ?? '-')}`);
      });
      return true;
    }

    case 'rename': {
      const sid = requireSession(ctx, cmd);
      if (!sid) return true;
      if (!arg) { ctx.pushSystem('Usage: /rename <title>'); return true; }
      ctx.client.send({ action: 'rename_session', session_id: sid, title: arg });
      ctx.setConversationTitle?.(arg);
      ctx.pushSystem(`Renamed session -> "${arg}".`);
      return true;
    }

    case 'delete': {
      const target = rest[0] || ctx.currentConversation;
      if (!target) { ctx.pushSystem('Usage: /delete [session_id]'); return true; }
      ctx.client.send({ action: 'delete_session', session_id: target });
      if (target === ctx.currentConversation) ctx.resetConversation?.();
      ctx.pushSystem(`Deleted session ${target}.`);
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
        const totals = (res.data.totals as Record<string, unknown> | undefined) ?? {};
        const models = ((res.data.by_model as Array<Record<string, unknown>> | undefined) ?? []).slice(0, 5);
        const lines = [
          `Usage${days ? ` (last ${days}d)` : ''}: ${Number(totals.total_tokens ?? 0).toLocaleString('en-US')} tokens (${String(totals.events ?? 0)} calls)`,
          `Billed: $${Number(totals.billed_cost ?? 0).toFixed(4)}  Included list: $${Number(totals.included_cost ?? 0).toFixed(4)}`,
        ];
        if (models.length) {
          lines.push(
            ...formatTableLines(
              models.map((m) => [
                `${String(m.provider ?? '')}/${String(m.model ?? '')}`,
                `${Number(m.total_tokens ?? 0).toLocaleString('en-US')} tok`,
                m.included ? 'Included' : `$${Number(m.cost ?? 0).toFixed(4)}`,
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
        ctx.client.send({ action: 'list_models' });
        ctx.openPicker('model');
        return true;
      }
      const filter = (rest[0] ?? '').toLowerCase();
      void fetchJson<{ models?: Array<Record<string, unknown>> }>('/api/models/enabled').then((res) => {
        if (!res.ok) { ctx.pushSystem(`/models failed: ${res.error}`); return; }
        let items = res.data.models ?? [];
        if (filter) {
          items = items.filter((m) => String(m.provider ?? '').toLowerCase().includes(filter));
        }
        if (!items.length) { ctx.pushSystem('No enabled models matched.'); return; }
        const lines = formatTableLines(
          items.map((m) => [
            `${String(m.provider ?? '')}/${String(m.id ?? '')}`,
            String(m.name ?? '-'),
            m.default ? 'default' : '',
          ]),
        );
        ctx.pushSystem(['Enabled models:', ...lines].join('\n'));
      });
      return true;
    }

    case 'scheduler': {
      const sub = (rest[0] ?? '').toLowerCase();
      if ((sub === 'enable' || sub === 'disable') && rest[1]) {
        const enabled = sub === 'enable';
        void fetchJson(`/api/scheduler/tasks/${encodeURIComponent(rest[1])}`, {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ enabled }),
        }).then((res) => {
          if (!res.ok) ctx.pushSystem(`/scheduler ${sub} failed: ${res.error}`);
          else ctx.pushSystem(`Scheduled task ${rest[1]} ${enabled ? 'enabled' : 'disabled'}.`);
        });
        return true;
      }
      void fetchJson<{ tasks?: Array<Record<string, unknown>> }>('/api/scheduler/tasks').then((res) => {
        if (!res.ok) { ctx.pushSystem(`/scheduler failed: ${res.error}`); return; }
        const tasks = res.data.tasks ?? [];
        if (!tasks.length) { ctx.pushSystem('No scheduled tasks.'); return; }
        const lines = formatTableLines(
          tasks.map((t) => [
            String(t.id ?? '?'),
            t.enabled ? 'on' : 'off',
            String(t.type ?? '-'),
            String(t.cron ?? t.run_at ?? '-'),
            String(t.title ?? '-'),
          ]),
        );
        ctx.pushSystem(['Scheduled tasks:', ...lines].join('\n'));
      });
      return true;
    }

    case 'gateway': {
      const sub = (rest[0] ?? '').toLowerCase();
      const path = sub === 'quotas'
        ? '/gateway/openai/v1/openprogram/quotas'
        : '/gateway/openai/v1/openprogram/statusline';
      void fetchJson<Record<string, unknown>>(path).then((res) => {
        if (!res.ok) { ctx.pushSystem(`/gateway failed: ${res.error}`); return; }
        const entries = Object.entries(res.data).map(([k, v]) => `${k}: ${JSON.stringify(v)}`);
        ctx.pushSystem(entries.length ? entries.join('\n') : 'Gateway: no data.');
      });
      return true;
    }

    case 'remote-access': {
      const sub = (rest[0] ?? '').toLowerCase();
      if ((sub === 'lan' || sub === 'anywhere') && (rest[1] === 'on' || rest[1] === 'off')) {
        void fetchJson<Record<string, unknown>>('/api/auth/remote-access', {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ [sub]: rest[1] === 'on' }),
        }).then((res) => {
          if (!res.ok) ctx.pushSystem(`/remote-access failed: ${res.error}`);
          else ctx.pushSystem(`Remote access updated: ${JSON.stringify(res.data)}`);
        });
        return true;
      }
      void fetchJson<Record<string, unknown>>('/api/auth/remote-access').then((res) => {
        if (!res.ok) { ctx.pushSystem(`/remote-access failed: ${res.error}`); return; }
        const lan = (res.data.lan as Record<string, unknown> | undefined) ?? {};
        const anyw = (res.data.anywhere as Record<string, unknown> | undefined) ?? {};
        ctx.pushSystem([
          `LAN (Same Wi-Fi): ${lan.on ? 'on' : 'off'} (${String(lan.address ?? '-')})`,
          `Anywhere: state=${String(anyw.state ?? 'off')} (${String(anyw.address ?? '-')})`,
        ].join('\n'));
      });
      return true;
    }

    case 'voice': {
      void fetchJson<Record<string, unknown>>('/api/voice/status').then((res) => {
        if (!res.ok) { ctx.pushSystem(`/voice failed: ${res.error}`); return; }
        ctx.pushSystem([
          `Voice engine: ${String(res.data.engine ?? 'auto')} (resolved: ${String(res.data.resolved_engine ?? '-')})`,
          `Language: ${String(res.data.language ?? 'auto')}  Model: ${String(res.data.model ?? '-')}`,
        ].join('\n'));
      });
      return true;
    }

    case 'machines': {
      waitOnce(
        ctx.client,
        ['machines'],
        (ev) => {
          if (ev.type !== 'machines') return;
          const items = (ev.data.items ?? []).filter((m) => m.id !== 'local');
          if (!items.length) { ctx.pushSystem('No remote machines configured (local only).'); return; }
          const lines = formatTableLines(
            items.map((m) => [
              String(m.id ?? '?'),
              String(m.name ?? '-'),
              m.enabled === false ? 'disabled' : 'enabled',
              String((m.connection as { kind?: string } | undefined)?.kind ?? '-'),
              String((m.status as { state?: string } | undefined)?.state ?? '-'),
            ]),
          );
          ctx.pushSystem(['Machines:', ...lines].join('\n'));
        },
        () => ctx.pushSystem('Timed out loading machines.'),
      );
      ctx.client.send({ action: 'list_machines' });
      return true;
    }

    case 'sandbox': {
      const sid = requireSession(ctx, cmd);
      if (!sid) return true;
      const sub = (rest[0] ?? '').toLowerCase();
      const body: { action: 'set_sandbox'; session_id: string; sandbox_enabled?: boolean | null } = {
        action: 'set_sandbox',
        session_id: sid,
      };
      if (sub === 'on') body.sandbox_enabled = true;
      else if (sub === 'off') body.sandbox_enabled = false;
      else if (sub === 'reset') body.sandbox_enabled = null;
      ctx.client.send(body);
      ctx.pushSystem(sub ? `Updated sandbox (${sub}).` : 'Requested sandbox status.');
      return true;
    }

    default:
      return false;
  }
}
