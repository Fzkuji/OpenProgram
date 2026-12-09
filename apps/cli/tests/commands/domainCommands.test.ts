import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  handleDomainSlash,
  isUrgentSlashCommand,
  URGENT_SLASH_COMMANDS,
  type DomainSlashContext,
} from '../../src/commands/domainCommands.js';
import { SLASH_COMMANDS } from '../../src/commands/registry.js';
import type { BackendClient, WsEnvelope, WsListener, WsRequest } from '../../src/ws/client.js';

function makeMockClient(): {
  client: BackendClient;
  sent: WsRequest[];
  emit: (ev: WsEnvelope) => void;
} {
  const sent: WsRequest[] = [];
  const listeners = new Set<WsListener>();
  const client = {
    send: (msg: WsRequest) => { sent.push(msg); },
    on: (cb: WsListener) => {
      listeners.add(cb);
      return () => listeners.delete(cb);
    },
    onState: () => () => {},
    getState: () => 'connected' as const,
  } as unknown as BackendClient;
  return {
    client,
    sent,
    emit: (ev) => { for (const fn of listeners) fn(ev); },
  };
}

function makeCtx(client: BackendClient, overrides: Partial<DomainSlashContext> = {}) {
  const system: string[] = [];
  const pickers: string[] = [];
  const titles: Array<string | undefined> = [];
  let resetCount = 0;
  const ctx: DomainSlashContext = {
    client,
    pushSystem: (t) => system.push(t),
    openPicker: (kind) => pickers.push(kind),
    currentConversation: 'local_s1',
    setConversationTitle: (t) => titles.push(t),
    resetConversation: () => { resetCount += 1; },
    ...overrides,
  };
  return { ctx, system, pickers, titles, getResetCount: () => resetCount };
}

const flush = () => new Promise((r) => setTimeout(r, 10));

describe('registry parity & urgent mid-turn dispatch', () => {
  it('registers all Wave C slash commands without duplicate names', () => {
    const names = SLASH_COMMANDS.map((c) => c.name);
    expect(new Set(names).size).toBe(names.length);
    for (const expected of [
      'harness', 'project', 'branch', 'branches', 'worktree', 'goal',
      'rename', 'delete', 'usage', 'models', 'scheduler', 'gateway',
      'remote-access', 'voice', 'machines', 'attended', 'unattended',
      'aliases', 'web',
    ]) {
      expect(names).toContain(expected);
    }
  });

  it('classifies urgent control/read-only slash commands accurately', () => {
    for (const cmd of URGENT_SLASH_COMMANDS) {
      expect(isUrgentSlashCommand(`/${cmd}`)).toBe(true);
    }
    expect(isUrgentSlashCommand('  /steer focus on tests  ')).toBe(true);
    expect(isUrgentSlashCommand('/compact')).toBe(false);
    expect(isUrgentSlashCommand('regular chat message')).toBe(false);
  });
});

describe('handleDomainSlash', () => {
  const originalFetch = globalThis.fetch;

  beforeEach(() => {
    process.env.OPENPROGRAM_BACKEND_URL = 'http://127.0.0.1:19999';
  });

  afterEach(() => {
    globalThis.fetch = originalFetch;
    delete process.env.OPENPROGRAM_BACKEND_URL;
    vi.restoreAllMocks();
  });

  it('returns false for non-domain commands and non-slash text', () => {
    const { client } = makeMockClient();
    const { ctx } = makeCtx(client);
    expect(handleDomainSlash('hello', ctx)).toBe(false);
    expect(handleDomainSlash('/help', ctx)).toBe(false);
  });

  it('/harness lists harnesses and switches active session harness', async () => {
    globalThis.fetch = vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
      const target = String(url);
      if (target.endsWith('/api/harnesses')) {
        return new Response(JSON.stringify({
          harnesses: [{ id: 'codex', installed: true, signedIn: true, permissionPreset: 'auto', version: '1.0' }],
        }), { status: 200 });
      }
      expect(target).toContain('/api/sessions/local_s1/harness');
      expect(init?.method).toBe('POST');
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    }) as typeof fetch;

    const { client } = makeMockClient();
    const { ctx, system, pickers } = makeCtx(client);

    expect(handleDomainSlash('/harness', ctx)).toBe(true);
    await flush();
    expect(pickers).toEqual(['harness']);

    expect(handleDomainSlash('/harness list', ctx)).toBe(true);
    await flush();
    expect(system.join('\n')).toContain('codex');

    expect(handleDomainSlash('/harness codex', ctx)).toBe(true);
    await flush();
    expect(system.join('\n')).toContain('Harness set to codex');
  });

  it('/project lists projects, opens picker, and moves sessions', () => {
    const { client, sent, emit } = makeMockClient();
    const { ctx, system, pickers } = makeCtx(client);

    expect(handleDomainSlash('/project', ctx)).toBe(true);
    expect(sent[0]).toEqual({ action: 'list_projects', session_id: 'local_s1' });
    emit({ type: 'projects_list', data: { projects: [{ id: 'p1', name: 'Alpha' }], current_project_id: 'default' } });
    expect(pickers).toEqual(['project']);

    expect(handleDomainSlash('/project move p1', ctx)).toBe(true);
    expect(sent[1]).toEqual({ action: 'move_session_to_project', session_id: 'local_s1', project_id: 'p1' });
    expect(system.join('\n')).toContain('Moving session local_s1 -> project p1');
  });

  it('/branches and /worktree dispatch canonical WS actions', () => {
    const { client, sent, emit } = makeMockClient();
    const { ctx, system, pickers } = makeCtx(client);

    expect(handleDomainSlash('/branches', ctx)).toBe(true);
    expect(pickers).toEqual(['branch']);
    expect(handleDomainSlash('/branches checkout msg_9', ctx)).toBe(true);
    expect(sent).toContainEqual({ action: 'checkout_branch', session_id: 'local_s1', head_msg_id: 'msg_9' });

    expect(handleDomainSlash('/worktree list', ctx)).toBe(true);
    emit({
      type: 'worktrees_list',
      data: { session_id: 'local_s1', worktrees: [{ id: 'wt_1', status: 'active', branch_name: 'feat', worktree_path: '/tmp/wt' }] },
    });
    expect(system.join('\n')).toContain('wt_1');

    expect(handleDomainSlash('/worktree keep wt_1', ctx)).toBe(true);
    emit({ type: 'keep_worktree_result', data: { worktree_id: 'wt_1', status: 'kept' } });
    expect(system.join('\n')).toContain('Worktree wt_1: kept.');
  });

  it('/goal, /usage, /cost, /models, /scheduler, /gateway, /remote-access, /voice call backend REST APIs', async () => {
    globalThis.fetch = vi.fn(async (url: RequestInfo | URL) => {
      const target = String(url);
      if (target.endsWith('/goal')) {
        return new Response(JSON.stringify({ text: 'Ship CLI', status: 'running', phase: 'executing', budget: { max_tokens: 1000 } }), { status: 200 });
      }
      if (target.includes('/api/usage/summary')) {
        return new Response(JSON.stringify({ totals: { total_tokens: 4200, events: 4, billed_cost: 0.12, included_cost: 0 }, by_model: [] }), { status: 200 });
      }
      if (target.endsWith('/api/models/enabled')) {
        return new Response(JSON.stringify({ models: [{ provider: 'openai', id: 'gpt-5', name: 'GPT-5', default: true }] }), { status: 200 });
      }
      if (target.includes('/api/scheduler/tasks')) {
        return new Response(JSON.stringify({ tasks: [{ id: 't1', enabled: true, type: 'recurring', cron: '0 * * * *', title: 'Hourly' }] }), { status: 200 });
      }
      if (target.includes('/gateway/openai/v1/openprogram/')) {
        return new Response(JSON.stringify({ connected: 2 }), { status: 200 });
      }
      if (target.endsWith('/api/auth/remote-access')) {
        return new Response(JSON.stringify({ lan: { on: true, address: 'http://192.168.1.5:18200' }, anywhere: { state: 'stopped' } }), { status: 200 });
      }
      if (target.endsWith('/api/voice/status')) {
        return new Response(JSON.stringify({ engine: 'local', resolved_engine: 'local', language: 'zh', model: 'tiny' }), { status: 200 });
      }
      return new Response('{}', { status: 404 });
    }) as typeof fetch;

    const { client } = makeMockClient();
    const { ctx, system } = makeCtx(client);

    for (const cmd of [
      '/goal status',
      '/goal pause',
      '/usage 7',
      '/cost',
      '/models openai',
      '/scheduler list',
      '/gateway status',
      '/remote-access status',
      '/voice',
    ]) {
      expect(handleDomainSlash(cmd, ctx)).toBe(true);
    }
    await flush();
    const text = system.join('\n');
    expect(text).toContain('Ship CLI');
    expect(text).toContain('4,200 tokens');
    expect(text).toContain('openai/gpt-5');
    expect(text).toContain('Hourly');
    expect(text).toContain('connected: 2');
    expect(text).toContain('LAN (Same Wi-Fi): on');
    expect(text).toContain('Voice engine: local');
  });

  it('/rename, /delete, /sandbox, and /machines send canonical WS actions', () => {
    const { client, sent, emit } = makeMockClient();
    const { ctx, system, titles, getResetCount } = makeCtx(client);

    expect(handleDomainSlash('/rename Sprint Review', ctx)).toBe(true);
    expect(sent).toContainEqual({ action: 'rename_session', session_id: 'local_s1', title: 'Sprint Review' });
    expect(titles).toEqual(['Sprint Review']);

    expect(handleDomainSlash('/sandbox on', ctx)).toBe(true);
    expect(sent).toContainEqual({ action: 'set_sandbox', session_id: 'local_s1', sandbox_enabled: true });

    expect(handleDomainSlash('/machines', ctx)).toBe(true);
    emit({ type: 'machines', data: { machines: [{ id: 'gpu-1', name: 'GPU Box', enabled: true, kind: 'ssh' }] } });
    expect(system.join('\n')).toContain('gpu-1');

    expect(handleDomainSlash('/delete', ctx)).toBe(true);
    expect(sent).toContainEqual({ action: 'delete_session', session_id: 'local_s1' });
    expect(getResetCount()).toBe(1);
  });
});
