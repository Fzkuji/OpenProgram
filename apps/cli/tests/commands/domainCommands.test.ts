import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  handleDomainSlash,
  isUrgentSlashCommand,
  signInState,
  URGENT_SLASH_COMMANDS,
  type DomainSlashContext,
} from '../../src/commands/domainCommands.js';
import { SLASH_COMMANDS } from '../../src/commands/registry.js';
import type { BackendClient, ConnectionState, WsEnvelope, WsListener, WsRequest } from '../../src/ws/client.js';

function makeMockClient(): {
  client: BackendClient;
  sent: (WsRequest & { request_id?: string })[];
  emit: (ev: object) => void;
  connect: (state: ConnectionState) => void;
  subscriptions: () => number;
} {
  const sent: WsRequest[] = [];
  const listeners = new Set<WsListener>();
  let state: ConnectionState = 'connected';
  const states = new Set<(state: ConnectionState) => void>();
  const client = {
    send: (msg: WsRequest) => { sent.push(msg); },
    sendNow: (msg: WsRequest) => { if (state !== 'connected') return false; sent.push(msg); return true; },
    on: (cb: WsListener) => {
      listeners.add(cb);
      return () => listeners.delete(cb);
    },
    onState: (cb: (state: ConnectionState) => void) => {
      states.add(cb); cb(state);
      return () => states.delete(cb);
    },
    getState: () => state,
  } as unknown as BackendClient;
  return {
    client,
    sent,
    connect: (next) => { state = next; for (const cb of states) cb(next); },
    subscriptions: () => listeners.size + states.size,
    emit: (ev) => { for (const fn of listeners) fn(ev as WsEnvelope); },
  };
}

function makeCtx(client: BackendClient, overrides: Partial<DomainSlashContext> = {}) {
  const system: string[] = [];
  const pickers: string[] = [];
  const titles: Array<string | undefined> = [];
  let resetCount = 0;
  const ctx: DomainSlashContext = {
    client,
    submitGoal: vi.fn(),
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
    // The panel only; with a word it is a message to the Worker.
    expect(isUrgentSlashCommand('/import')).toBe(true);
    expect(isUrgentSlashCommand('/import undo')).toBe(false);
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
      if (target.split('?')[0]!.endsWith('/api/harnesses')) {
        return new Response(JSON.stringify({
          harnesses: [{ id: 'codex', installed: true, signedIn: true, permissionPreset: 'auto', version: '1.0' }],
        }), { status: 200 });
      }
      expect(target).toContain('/api/sessions/local_s1/harness');
      expect(init?.method).toBe('POST');
      expect(JSON.parse(String(init?.body))).toEqual({ harness: 'codex' });
      return new Response(JSON.stringify({ session_id: 'local_s1', switched: true, chat: { harness: 'codex' } }), { status: 200 });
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

  it('says how to sign in to an ACP agent before the first message', async () => {
    const asked: string[] = [];
    globalThis.fetch = vi.fn(async (url: RequestInfo | URL) => {
      const target = String(url);
      asked.push(target);
      return target.split('?')[0]!.endsWith('/check')
        ? Response.json({ harness: { id: 'pi', label: 'Pi', installed: true, signedIn: false, models: [],
          signIn: { state: 'unauthenticated', command: 'pi', then: '/login' } } })
        : Response.json({ session_id: 'local_s1', switched: true, chat: { harness: 'pi' } });
    }) as typeof fetch;
    const { client } = makeMockClient();
    const { ctx, system } = makeCtx(client);
    handleDomainSlash('/harness pi', ctx);
    await flush();
    await flush();
    expect(asked.some(target => target.endsWith('/api/harnesses/pi/check?session_id=local_s1'))).toBe(true);
    expect(system.at(-1)).toBe('Pi is not signed in. Run `pi` in a terminal and enter /login, then /harness check pi.');
    handleDomainSlash('/harness check', ctx);
    expect(system.at(-1)).toContain('/harness check <id>');
  });

  it('names what to run where the project is when an agent is missing there', async () => {
    const setup = { machine: 'The box', connect: 'wsl -d Ubuntu', install: 'npm install -g @openai/codex', signIn: 'codex login', then: '' };
    globalThis.fetch = vi.fn(async (url: RequestInfo | URL) => String(url).includes('/check')
      ? Response.json({ harness: { id: 'codex', label: 'Codex', installed: false, signedIn: false, models: [], setup } })
      : Response.json({ error: 'harness_unavailable', code: 'not_installed', setup }, { status: 409 })) as typeof fetch;
    const { client } = makeMockClient();
    const { ctx, system } = makeCtx(client);
    handleDomainSlash('/harness codex', ctx);
    await flush();
    await flush();
    expect(system.at(-1)).toBe([
      'Codex is not installed on The box.',
      '  Open a terminal there: wsl -d Ubuntu',
      '  Install: npm install -g @openai/codex',
      '  Sign in: codex login',
      '  Then: /harness check codex',
    ].join('\n'));
  });

  it('names what an agent on this computer needs', async () => {
    const setup = { machine: '', connect: '', install: 'npm install -g @github/copilot', url: '', signIn: 'copilot login', then: '' };
    let harness: object = { id: 'copilot', label: 'GitHub Copilot CLI', installed: false, setup };
    globalThis.fetch = vi.fn(async () => Response.json({ harness })) as typeof fetch;
    const { client } = makeMockClient();
    const { ctx, system } = makeCtx(client);
    const said = async (row: object) => {
      harness = row;
      handleDomainSlash('/harness check it', ctx);
      await flush();
      return system.at(-1);
    };
    expect(await said(harness)).toBe([
      'GitHub Copilot CLI is not installed on this computer.',
      '  Install: npm install -g @github/copilot',
      '  Sign in: copilot login',
      '  Then: /harness check copilot',
    ].join('\n'));
    expect(await said({ id: 'acp-qwen', label: 'Qwen', installed: false })).toContain('harnesses edit acp-qwen --command');
    expect(await said({ id: 'acp-qwen', label: 'Qwen', installed: true, signedIn: true, missingEnv: ['KEY'] }))
      .toContain('harnesses edit acp-qwen --env KEY=VALUE');
    expect(signInState({ id: 'x', signedIn: true, checkError: 'x did not start: no' })).toBe('did not start');
  });

  it('/harness import lists an agent\'s own conversations and brings them in a few at a time', async () => {
    const candidates = Array.from({ length: 6 }, (_, at) => ({ source_id: `s${at}`, title: `Chat ${at}`, state: at ? 'new' : 'imported' }));
    const sent: string[][] = [];
    globalThis.fetch = vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
      if (String(url).includes('/pi/')) return Response.json({ error: 'no', code: 'not_supported' }, { status: 409 });
      if (!String(url).endsWith('/import')) return Response.json({ candidates });
      const { ids } = JSON.parse(String(init?.body)) as { ids: string[] };
      sent.push(ids);
      return Response.json({ results: ids.map(() => ({ status: 'created' })) });
    }) as typeof fetch;
    const { client } = makeMockClient();
    const { ctx, system } = makeCtx(client);
    const run = async (line: string) => {
      handleDomainSlash(line, ctx);
      for (let at = 0; at < 6; at += 1) await flush();
      return system.at(-1);
    };
    expect(await run('/harness import opencode')).toMatch(/^5 to import:\ns1 .*Chat 1/);
    expect(sent).toEqual([]);
    expect(await run('/harness import opencode nope')).toBe('Not one of its conversations: nope');
    expect(await run('/harness import opencode all')).toBe('Imported 5 conversations. /resume opens them.');
    expect(sent).toEqual([['s1', 's2', 's3', 's4'], ['s5']]);
    expect(await run('/harness import pi')).toContain('does not list its conversations');
  });

  it('/harness import reads conversations again whose agent gives no time', async () => {
    const candidates = [{ source_id: 'a', title: 'A', state: 'unchecked' }, { source_id: 'b', title: 'B', state: 'imported' }];
    const sent: string[][] = [];
    globalThis.fetch = vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
      if (!String(url).endsWith('/import')) return Response.json({ candidates });
      const { ids } = JSON.parse(String(init?.body)) as { ids: string[] };
      sent.push(ids);
      return Response.json({ results: ids.map(() => ({ status: 'appended' })) });
    }) as typeof fetch;
    const { client } = makeMockClient();
    const { ctx, system } = makeCtx(client);
    const run = async (line: string) => {
      handleDomainSlash(line, ctx);
      for (let at = 0; at < 6; at += 1) await flush();
      return system.at(-1);
    };
    expect(await run('/harness import goose')).toContain('/harness import goose all reads the 1 that were read before again');
    expect(await run('/harness import goose all')).toBe('Imported 1 conversation. /resume opens them.');
    expect(sent).toEqual([['a']]);
  });

  it('/project lists projects, opens picker, and moves sessions', () => {
    const { client, sent, emit } = makeMockClient();
    const { ctx, system, pickers } = makeCtx(client);

    expect(handleDomainSlash('/project', ctx)).toBe(true);
    expect(sent[0]).toEqual({ action: 'list_projects', session_id: 'local_s1', request_id: expect.any(String) });
    emit({ type: 'projects_list', data: { action: 'list_projects', session_id: 'local_s1', request_id: sent[0]!.request_id, status: 'ready', projects: [{ id: 'p1', name: 'Alpha' }], current_project_id: 'default' } });
    expect(pickers).toEqual(['project']);

    expect(handleDomainSlash('/project move p1', ctx)).toBe(true);
    expect(sent[1]).toEqual({ action: 'move_session_to_project', session_id: 'local_s1', project_id: 'p1', request_id: expect.any(String) });
    expect(system.join('\n')).not.toContain('Moved session');
    emit({ type: 'session_moved', data: { action: 'move_session_to_project', session_id: 'local_s1', request_id: sent[1]!.request_id, project_id: 'p1', ok: true } });
    expect(system.join('\n')).toContain('Moved session local_s1 -> project p1');
  });

  it('/branches and /worktree dispatch canonical WS actions', () => {
    const { client, sent, emit } = makeMockClient();
    const { ctx, system, pickers } = makeCtx(client);

    expect(handleDomainSlash('/branches', ctx)).toBe(true);
    expect(pickers).toEqual([]);
    emit({ type: 'branches_list', data: { action: 'list_branches', session_id: 'local_s1', request_id: sent[0]!.request_id, branches: [{ head_msg_id: 'msg_9', name: 'second' }] } });
    expect(pickers).toEqual(['branch']);
    expect(handleDomainSlash('/branches checkout msg_9', ctx)).toBe(true);
    expect(sent).toContainEqual({ action: 'checkout_branch', session_id: 'local_s1', head_msg_id: 'msg_9', request_id: expect.any(String) });

    expect(handleDomainSlash('/worktree list', ctx)).toBe(true);
    emit({
      type: 'worktrees_list',
      data: { action: 'list_worktrees', session_id: 'local_s1', request_id: sent[2]!.request_id, worktrees: [{ id: 'wt_1', status: 'active', branch_name: 'feat', worktree_path: '/tmp/wt' }] },
    });
    expect(system.join('\n')).toContain('wt_1');

    expect(handleDomainSlash('/worktree keep wt_1', ctx)).toBe(true);
    emit({ type: 'keep_worktree_result', data: { action: 'keep_worktree', request_id: sent[3]!.request_id, worktree_id: 'wt_1', status: 'kept' } });
    expect(system.join('\n')).toContain('Worktree wt_1: kept.');
  });

  it('distinguishes goal controls from new turns and preserves command argument whitespace', () => {
    const { ctx } = makeCtx(makeMockClient().client);
    for (const text of ['/goal', '/GOAL pause', '/goal set set  up X', '/goal persistent 2h task', '/goal resume',
      '/goal edit cancel subscriptions', '/goal budget tokens=0', '/goal clear', '/goal stop', '/goal wake']) {
      expect(handleDomainSlash(text, ctx)).toBe(true);
    }
    expect(vi.mocked(ctx.submitGoal).mock.calls).toEqual([
      ['/goal status', false], ['/goal pause', false], ['/goal --set set  up X', true],
      ['/goal persistent 2h task', true], ['/goal resume', true], ['/goal edit cancel subscriptions', false],
      ['/goal budget tokens=0', false], ['/goal clear', false], ['/goal stop', false], ['/goal wake', false],
    ]);
  });

  it('/usage, /cost, /models, /scheduler, /gateway, /remote-access, /voice call backend REST APIs', async () => {
    globalThis.fetch = vi.fn(async (url: RequestInfo | URL) => {
      const target = String(url);
      if (target.includes('/api/usage/summary')) {
        return new Response(JSON.stringify({ totals: { total_tokens: 4200, events: 4, billed_cost: 0.12, included_cost: 0 }, by_model: [] }), { status: 200 });
      }
      if (target.endsWith('/api/models/enabled')) {
        return new Response(JSON.stringify({ models: [{ provider: 'openai', id: 'gpt-5', name: 'GPT-5', default: true }] }), { status: 200 });
      }
      if (target.includes('/api/scheduler/tasks')) {
        return new Response(JSON.stringify([{ id: 't1', enabled: true, type: 'recurring', cron: '0 * * * *', title: 'Hourly' }]), { status: 200 });
      }
      if (target.endsWith('/gateway/openai/v1/openprogram/statusline?format=json')) {
        return new Response(JSON.stringify({
          text: 'codex 5h 62%', model: '', accounts: [{ provider: 'codex', windows: [{ name: '5h', used_fraction: 0.62 }] }],
        }), { status: 200 });
      }
      if (target.endsWith('/api/auth/remote-access')) {
        return new Response(JSON.stringify({ lan: { on: true, address: 'http://192.168.1.5:18200' }, anywhere: { on: false, state: 'off', address: null } }), { status: 200 });
      }
      if (target.endsWith('/api/voice/status')) {
        return new Response(JSON.stringify({ engine: 'local', resolved_engine: 'local', language: 'zh', model: 'tiny' }), { status: 200 });
      }
      return new Response('{}', { status: 404 });
    }) as typeof fetch;

    const { client } = makeMockClient();
    const { ctx, system } = makeCtx(client);

    for (const cmd of [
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
    expect(text).toContain('4,200 tokens');
    expect(text).toContain('openai/gpt-5');
    expect(text).toContain('Hourly');
    expect(text).toContain('codex');
    expect(text).toContain('5h 62%');
    expect(text).toContain('LAN (Same Wi-Fi): on');
    expect(text).toContain('Voice engine: local');
  });

  it('/rename, /delete, /sandbox, and /machines send canonical WS actions', () => {
    const { client, sent, emit } = makeMockClient();
    const { ctx, system, titles, getResetCount } = makeCtx(client);

    expect(handleDomainSlash('/rename Sprint Review', ctx)).toBe(true);
    expect(sent).toContainEqual({ action: 'rename_session', session_id: 'local_s1', title: 'Sprint Review', request_id: expect.any(String) });
    expect(titles).toEqual([]);
    emit({ type: 'session_rename_result', data: { action: 'rename_session', session_id: 'local_s1', title: 'Sprint Review', status: 'ok', request_id: sent[0]!.request_id } });
    expect(titles).toEqual(['Sprint Review']);

    expect(handleDomainSlash('/sandbox on', ctx)).toBe(true);
    expect(sent).toContainEqual({ action: 'set_sandbox', session_id: 'local_s1', sandbox_enabled: true, request_id: expect.any(String) });
    emit({ type: 'sandbox_changed', data: { action: 'set_sandbox', session_id: 'local_s1', sandbox_enabled: true, sandbox: true, request_id: sent[1]!.request_id } });
    expect(system.join('\n')).toContain('Sandbox: on');

    expect(handleDomainSlash('/machines', ctx)).toBe(true);
    emit({ type: 'machines', data: { action: 'list_machines', request_id: sent[2]!.request_id, items: [{ id: 'gpu-1', name: 'GPU Box', enabled: true, kind: 'ssh' }] } });
    expect(system.join('\n')).toContain('gpu-1');

    expect(handleDomainSlash('/delete', ctx)).toBe(true);
    expect(sent).toContainEqual({ action: 'delete_session', session_id: 'local_s1', request_id: expect.any(String) });
    expect(getResetCount()).toBe(0);
    emit({ type: 'session_delete_result', data: { action: 'delete_session', session_id: 'local_s1', request_id: sent[3]!.request_id, status: 'deleted' } });
    expect(getResetCount()).toBe(1);
  });
});

describe('Worker session controls', () => {
  const sid = 'local_s1';
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it.each(['openprogram', 'default', 'native'])('binds /harness %s to the selected branch', async alias => {
    const { client } = makeMockClient();
    const { ctx, system } = makeCtx(client, { branchId: 'original' });
    const post = vi.fn(async (_url: unknown, _opts?: RequestInit) => Response.json({ session_id: sid, unchanged: true }));
    vi.stubGlobal('fetch', post);
    handleDomainSlash('/harness ' + alias, ctx);
    await flush();
    expect(post).toHaveBeenCalledTimes(1);
    expect(JSON.parse(String(post.mock.calls[0]![1]?.body))).toEqual({ harness: 'openprogram', branch_id: 'original' });
    expect(system).toEqual(['Harness set to openprogram.']);
  });

  it('rejects an unconfirmed harness or a success for another branch', async () => {
    const { client } = makeMockClient();
    const { ctx, system } = makeCtx(client, { branchId: 'original' });
    for (const body of [{ session_id: sid }, { session_id: sid, switched: true, branch_id: 'other' }]) {
      vi.stubGlobal('fetch', vi.fn(async () => Response.json(body)));
      handleDomainSlash('/harness native', ctx);
      await flush();
    }
    expect(system.join(' ')).not.toContain('Harness set');
    expect(system.join(' ')).toContain('unconfirmed');
  });

  it('does not present stale REST responses as success on another selection', async () => {
    let current = true;
    const { client } = makeMockClient();
    const { ctx, system, pickers } = makeCtx(client, { isCurrent: () => current });
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({ session_id: sid, harnesses: [{ id: 'external' }] })));
    handleDomainSlash('/harness', ctx);
    handleDomainSlash('/harness native', ctx);
    current = false;
    await flush();
    expect(system).toEqual([]);
    expect(pickers).toEqual([]);
  });

  it('does not attribute a list or a move to another session or an unrelated broadcast', () => {
    const { client, sent, emit, subscriptions } = makeMockClient();
    const { ctx, system, pickers } = makeCtx(client);
    handleDomainSlash('/project', ctx);
    const request_id = sent[0]!.request_id;
    emit({ type: 'projects_list', data: { action: 'list_projects', session_id: sid, status: 'ready', projects: [] } });
    emit({ type: 'projects_list', data: { action: 'list_projects', session_id: 'other', request_id, status: 'ready', projects: [] } });
    emit({ type: 'projects_list', data: { session_id: sid, request_id, status: 'ready', projects: [] } });
    expect(pickers).toEqual([]);
    expect(system).toEqual([]);
    emit({ type: 'projects_list', data: { action: 'list_projects', session_id: sid, request_id, status: 'error', projects: null, error: 'registry_failed' } });
    expect(system.join('\n')).toContain('registry_failed');
    expect(pickers).toEqual([]);
    handleDomainSlash('/project move destination', ctx);
    const target = { action: 'move_session_to_project', session_id: sid, request_id: sent[1]!.request_id, project_id: 'destination' };
    emit({ type: 'session_moved', data: { ...target, project_id: 'other', ok: true } });
    emit({ type: 'session_moved', data: { ...target, ok: false, error: 'session_busy' } });
    expect(system.join('\n')).toContain('session_busy');
    expect(system.join('\n')).not.toContain('Moved session');
    expect(subscriptions()).toBe(0);
  });

  it('matches interleaved worktrees by operation and id, including refusal', () => {
    const { client, sent, emit } = makeMockClient();
    const { ctx, system } = makeCtx(client);
    handleDomainSlash('/worktree keep one', ctx);
    handleDomainSlash('/worktree keep two', ctx);
    const type = 'keep_worktree_result';
    emit({ type, data: { action: 'keep_worktree', worktree_id: 'two', request_id: sent[0]!.request_id, status: 'kept' } });
    expect(system).toEqual([]);
    emit({ type, data: { action: 'keep_worktree', worktree_id: 'two', request_id: sent[1]!.request_id, status: 'kept' } });
    emit({ type, data: { action: 'keep_worktree', worktree_id: 'one', request_id: sent[0]!.request_id, status: 'active', error: 'in use' } });
    expect(system).toEqual(['Worktree two: kept.', '/worktree keep failed: in use']);
  });

  it('shows effective sandbox state, rejects invalid syntax, and reports a branch conflict', () => {
    const { client, sent, emit } = makeMockClient();
    const { ctx, system } = makeCtx(client, { branchId: 'chosen' });
    handleDomainSlash('/sandbox typo', ctx);
    expect(sent).toEqual([]);
    handleDomainSlash('/sandbox reset', ctx);
    expect(sent[0]).toMatchObject({ branch_id: 'chosen', sandbox_enabled: null });
    const base = { session_id: sid, action: 'set_sandbox', request_id: sent[0]!.request_id };
    emit({ type: 'sandbox_changed', data: { ...base, branch_id: 'other', sandbox: true } });
    emit({ type: 'sandbox_changed', data: { ...base, error: 'branch_config_conflict' } });
    expect(system.join('\n')).toContain('branch_config_conflict');
    handleDomainSlash('/sandbox', ctx);
    expect(sent[1]).not.toHaveProperty('sandbox_enabled');
    emit({ type: 'sandbox_changed', data: {
      ...base, request_id: sent[1]!.request_id, branch_id: 'chosen', sandbox: false,
      sandbox_source: 'inherited', sandbox_available: false, sandbox_unavailable_reason: 'missing runtime',
    } });
    expect(system.join('\n')).toContain('Sandbox: off');
    expect(system.join('\n')).toContain('missing runtime');
    handleDomainSlash('/sandbox', ctx);
    emit({ type: 'sandbox_changed', data: {
      ...base, request_id: sent[2]!.request_id, branch_id: 'chosen', sandbox: true,
      sandbox_available: true, sandbox_limits_writing_only: true,
    } });
    expect(system.join('\n')).toContain('Sandbox: on — limits writing only');
  });

  it.each(['session_delete_result', 'operation_error', 'action_error', 'error'])('keeps the conversation on %s rejection', type => {
    const { client, sent, emit, subscriptions } = makeMockClient();
    const { ctx, system, getResetCount } = makeCtx(client);
    handleDomainSlash('/delete', ctx);
    const target = { session_id: sid, action: 'delete_session', request_id: sent[0]!.request_id };
    emit({ type: 'session_deleted', session_id: sid });
    emit({ type: 'session_delete_result', data: { ...target, session_id: 'other', status: 'deleted' } });
    emit({ type: 'error', session_id: sid, action: 'delete_session', error: 'forbidden' });
    expect(system).toEqual([]);
    emit(type === 'error' ? { type, ...target, error: 'forbidden' } : { type, data: { ...target, status: 'failed', code: 'forbidden' } });
    emit({ type: 'session_delete_result', data: { ...target, status: 'deleted' } });
    expect(system.join('\n')).toMatch(/failed|forbidden/i);
    expect(getResetCount()).toBe(0);
    expect(subscriptions()).toBe(0);
  });

  it('ignores a late delete after selecting a different session and resets only once on confirmation', () => {
    const { client, sent, emit } = makeMockClient();
    let current = true;
    const { ctx, getResetCount } = makeCtx(client, { isCurrent: () => current });
    const receipt = () => emit({ type: 'session_delete_result', data: {
      session_id: sid, action: 'delete_session', request_id: sent.at(-1)!.request_id, status: 'deleted',
    } });
    handleDomainSlash('/delete', ctx);
    current = false;
    receipt();
    expect(getResetCount()).toBe(0);
    current = true;
    handleDomainSlash('/delete', ctx);
    receipt();
    emit({ type: 'session_deleted', session_id: sid });
    receipt();
    expect(getResetCount()).toBe(1);
  });

  it('never enqueues writes on a closed socket, retries on reconnect, or leaves a receipt listener', () => {
    vi.useFakeTimers();
    const { client, sent, emit, connect, subscriptions } = makeMockClient();
    const { ctx, titles, getResetCount, system } = makeCtx(client);
    connect('disconnected');
    handleDomainSlash('/delete', ctx);
    expect(sent).toEqual([]);
    expect(subscriptions()).toBe(0);
    connect('connected');
    handleDomainSlash('/delete', ctx);
    connect('disconnected');
    connect('connected');
    expect(subscriptions()).toBe(0);
    expect(sent).toHaveLength(1);
    emit({ type: 'session_delete_result', data: { ...sent[0], status: 'deleted' } });
    expect(getResetCount()).toBe(0);
    handleDomainSlash('/rename New title', ctx);
    vi.advanceTimersByTime(90_000);
    emit({ type: 'session_rename_result', data: { ...sent[1], status: 'ok' } });
    expect(subscriptions()).toBe(0);
    expect(vi.getTimerCount()).toBe(0);
    expect(titles).toEqual([]);
    expect(system.join('\n')).toMatch(/unconfirmed/i);
  });

  it('preserves the current branch until its exact checkout succeeds or fails', () => {
    const { client, sent, emit } = makeMockClient();
    const finishCheckout = vi.fn();
    const { ctx, system } = makeCtx(client, { finishCheckout, branchId: 'a' });
    handleDomainSlash('/branch checkout m1', ctx);
    handleDomainSlash('/branches delete', ctx);
    expect(sent).toHaveLength(1);
    const type = 'branch_checked_out';
    emit({ type, data: { ...sent[0], head_msg_id: 'wrong', ok: true } });
    expect(finishCheckout).not.toHaveBeenCalled();
    emit({ type, data: { ...sent[0], ok: false, error: 'wrong_head' } });
    expect(finishCheckout).toHaveBeenCalledWith('refused');
    expect(system.join(' ')).toContain('wrong_head');
    handleDomainSlash('/branch rename', ctx);
    expect(sent[1]).toMatchObject({ action: 'auto_name_branch', session_id: sid, expected_branch_id: 'a' });
    emit({ type: 'branch_renamed', data: { ...sent[1], ok: false, error: 'not_available' } });
    expect(system.join(' ')).toContain('not_available');
    handleDomainSlash('/branches rename New branch', ctx);
    expect(system.join(' ')).not.toContain('New branch');
    emit({ type: 'branch_renamed', data: { ...sent[2], ok: true } });
    expect(system.join(' ')).toContain('New branch');
    handleDomainSlash('/branch delete', ctx);
    expect(sent[3]).toMatchObject({ action: 'delete_branch', expected_branch_id: 'a' });
    emit({ type: 'branch_deleted', data: { ...sent[3], ok: true, new_head: 'previous', deleted: 1 } });
    expect(finishCheckout).toHaveBeenLastCalledWith('switched');
  });

  it('cannot mutate an unknown branch implicitly, but keeps an explicit target', () => {
    const { client, sent, emit } = makeMockClient();
    const { ctx, system } = makeCtx(client);
    for (const command of ['/branch rename', '/branch rename named', '/branches delete']) {
      handleDomainSlash(command, ctx);
    }
    expect(sent).toEqual([]);
    expect(system).toHaveLength(3);
    for (const message of system) expect(message).toMatch(/branch.*unknown/i);
    handleDomainSlash('/branch delete explicit', ctx);
    expect(sent).toMatchObject([{ action: 'delete_branch', head_msg_id: 'explicit' }]);
    expect(sent[0]).not.toHaveProperty('expected_branch_id');
    emit({ type: 'branch_deleted', data: { ...sent[0], ok: false, error: 'protected' } });
    expect(system.at(-1)).toContain('protected');
  });

  it('retires only branch-bound requests while the same session stays open', () => {
    const { client, sent, emit, subscriptions } = makeMockClient();
    const scope = new AbortController();
    const { ctx, titles, getResetCount, pickers } = makeCtx(client, { viewSignal: scope.signal });
    handleDomainSlash('/rename renamed', ctx);
    handleDomainSlash('/delete', ctx);
    handleDomainSlash('/branch', ctx);
    scope.abort();
    emit({ type: 'branches_list', data: { ...sent[2], branches: [{ name: 'Old', head_msg_id: 'old' }] } });
    emit({ type: 'session_rename_result', data: { ...sent[0], status: 'ok' } });
    emit({ type: 'session_delete_result', data: { ...sent[1], status: 'deleted' } });
    expect(pickers).toEqual([]);
    expect(titles).toEqual(['renamed']);
    expect(getResetCount()).toBe(1);
    expect(subscriptions()).toBe(0);
  });

  it('removes all pending operations when leaving the session', () => {
    const { client, sent, emit, subscriptions } = makeMockClient();
    const scope = new AbortController();
    const { ctx, titles, getResetCount } = makeCtx(client, { signal: scope.signal });
    handleDomainSlash('/rename renamed', ctx);
    handleDomainSlash('/delete', ctx);
    scope.abort();
    expect(subscriptions()).toBe(0);
    emit({ type: 'session_rename_result', data: { ...sent[0], status: 'ok' } });
    emit({ type: 'session_delete_result', data: { ...sent[1], status: 'deleted' } });
    expect(titles).toEqual([]);
    expect(getResetCount()).toBe(0);
  });

  it('reports partial prices without changing a known zero', async () => {
    const { client } = makeMockClient();
    const { ctx, system } = makeCtx(client);
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({
      totals: { billed_cost: 0.4, cost_known: false, unpriced_events: 2, included_cost: 0, unknown_cost_events: 2 },
      by_model: [
        { provider: 'p', model: 'partial', cost: 0.4, unpriced_events: 1 },
        { provider: 'p', model: 'unpriced', cost: 0, unpriced_events: 1 },
        { provider: 'p', model: 'priced', cost: 0, unpriced_events: 0 },
        { provider: 'p', model: 'plan', included: true, unpriced_events: 0 },
      ],
    })));
    handleDomainSlash('/usage', ctx);
    await flush();
    expect(system[0]).toMatch(/Billed: unknown.*\$0\.4000/i);
    expect(system[0]).toMatch(/p\/partial.*unknown.*\$0\.4000/i);
    expect(system[0]).toMatch(/p\/unpriced.*unknown/i);
    expect(system[0]).toMatch(/p\/priced.*\$0\.0000/);
    expect(system[0]).toMatch(/p\/plan.*Included/);
  });
});
