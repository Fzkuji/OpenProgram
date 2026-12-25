/** Exercise the terminal command entry and authorized request path, substituting only fetch. */
import { createElement } from 'react';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import stripAnsi from 'strip-ansi';
import { KEYS, renderWithKeys } from '../keyHarness.js';
import { REPL } from '../../src/screens/REPL.js';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { handleDomainSlash } from '../../src/commands/domainCommands.js';
import type { BackendClient } from '../../src/ws/client.js';

const base = 'http://worker.invalid';
const secret = 'NEVER-SHOW';
const task = { id: 't1', enabled: true, type: 'recurring', cron: '0 * * * *', title: 'Hourly' };
const access = {
  lan: { on: true, address: 'http://192.168.1.5:18200' },
  anywhere: { on: false, state: 'off', address: null },
};
const model = { provider: 'acme', id: 'fast', name: 'Fast' };

beforeEach(() => {
  vi.stubEnv('OPENPROGRAM_BACKEND_URL', base);
  vi.stubEnv('OPENPROGRAM_BACKEND_TOKEN', secret);
});
afterEach(() => {
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
  vi.restoreAllMocks();
});

async function run(line: string, result: Response | Error) {
  const fetch = vi.fn(async (_url: string, _init: RequestInit) => {
    if (result instanceof Error) throw result;
    return result;
  });
  vi.stubGlobal('fetch', fetch);
  const pushSystem = vi.fn((_message: string) => {});
  const send = vi.fn();
  expect(handleDomainSlash(line, {
    client: { send } as unknown as BackendClient, pushSystem, openPicker: vi.fn(), submitGoal: vi.fn(),
  })).toBe(true);
  await new Promise<void>(resolve => setImmediate(resolve));
  expect(send).not.toHaveBeenCalled();
  expect(pushSystem).toHaveBeenCalledTimes(1);
  expect(fetch).toHaveBeenCalledTimes(1);
  const [url, init] = fetch.mock.calls[0]!;
  expect(new Headers(init.headers).get('authorization')).toBe('Bearer ' + secret);
  const text = pushSystem.mock.calls[0]![0];
  expect(text).not.toContain(secret);
  return { text, url, init };
}

describe('Worker REST commands', () => {
  it('lists the top-level scheduler array including once and webhook tasks, with no raw payload', async () => {
    const { text, url } = await run('/scheduler list', Response.json([
      { ...task, command: secret, execution: { signature: secret } },
      { id: 't2', title: 'Once', enabled: false, type: 'once', run_at: '2027-01-02T03:04Z' },
      { id: 't3', title: 'Webhook', enabled: true, type: 'webhook' },
    ]));
    expect(url).toBe(base + '/api/scheduler/tasks');
    expect(text).toMatch(/t1\s+on\s+recurring\s+0 \* \* \* \*\s+Hourly/);
    expect(text).toMatch(/t2\s+off\s+once\s+2027-01-02T03:04Z\s+Once/);
    expect(text).toContain('Webhook');
    expect((await run('/scheduler', Response.json([]))).text).toContain('No scheduled tasks.');
  });

  it('confirms only the named task with the requested boolean, and never retries a write', async () => {
    const { text, url, init } = await run('/scheduler disable t1', Response.json({ ...task, enabled: false }));
    expect(url).toBe(base + '/api/scheduler/tasks/t1');
    expect(init.method).toBe('PATCH');
    expect(JSON.parse(String(init.body))).toEqual({ enabled: false });
    expect(text).toContain('Scheduled task t1 disabled.');
    for (const reply of [task, { ...task, id: 'other', enabled: false }, { enabled: false }, { ...task, enabled: 0 }]) {
      expect((await run('/scheduler disable t1', Response.json(reply))).text).toMatch(/unconfirmed.*\/scheduler list/i);
    }
  });

  it('requests JSON, formats gateway windows and never exposes account names or raw status text', async () => {
    const { text, url } = await run('/gateway status', Response.json({
      text: '→ alpha | acme ' + secret + ' 5h 62%', model: 'alpha',
      accounts: [{ provider: 'acme', name: secret, account: secret, last: true,
        windows: [{ name: '5h', used_fraction: 0.62 }, { name: '7d', used_fraction: 0 }] }],
    }));
    expect(url).toBe(base + '/gateway/openai/v1/openprogram/statusline?format=json');
    expect(text).toMatch(/alpha[\s\S]*acme.*5h 62%.*7d 0%/);
    expect((await run('/gateway', Response.json({ text: '', model: '', accounts: [] }))).text).toMatch(/No gateway/i);
  });

  it('shows provider and search quotas while omitting account, masked key, login and error data', async () => {
    const { text, url } = await run('/gateway quotas', Response.json({
      object: 'list', data: [
        { provider: 'acme', account: secret, user: secret, label: secret, stale: true,
          limits: [{ label: 'week', used_fraction: 0.31 }, { limit_key: 'day', used_fraction: null }] },
        { provider: 'other', account: secret, limits: [], read_error: secret },
      ],
      search: [{ service: 'tavily', known: true, used: 5, limit: 10, key: secret },
        { service: 'extra', known: false, key: secret, err: secret, used: 0, limit: 0 }],
    }));
    expect(url).toBe(base + '/gateway/openai/v1/openprogram/quotas');
    expect(text).toMatch(/acme.*week 31%.*day unknown.*stale/);
    expect(text).toMatch(/other.*unavailable/);
    expect(text).toContain('tavily 5/10');
    expect(text).toContain('extra unknown');
    expect((await run('/gateway quotas', Response.json({ object: 'list', data: [], search: [] }))).text).toMatch(/No gateway/i);
  });

  it('checks the changed switch, distinguishes setup from running, and hides authentication URLs', async () => {
    const { text, url, init } = await run('/remote-access lan on', Response.json(access));
    expect(url).toBe(base + '/api/auth/remote-access');
    expect(init.method).toBe('PUT');
    expect(JSON.parse(String(init.body))).toEqual({ lan: true });
    expect(text).toContain('LAN (Same Wi-Fi): on (http://192.168.1.5:18200)');
    const switched = (state: string, on = true) => Response.json({
      ...access, anywhere: { state, on, login_url: secret, enable_url: secret, message: secret,
        address: state === 'running' ? 'https://device.invalid' : null },
    });
    for (const state of ['needs_login', 'needs_funnel', 'starting', 'error']) {
      const next = await run('/remote-access anywhere on', switched(state));
      expect(next.text).toContain(state);
      expect(next.text).toContain(state === 'starting' ? '/remote-access status' : 'Settings → Devices');
      expect(next.text).not.toMatch(/updated|running|enabled/i);
    }
    const running = await run('/remote-access anywhere on', switched('running'));
    expect(running.text).toMatch(/running.*https:\/\/device.invalid/);
    expect(JSON.parse(String(running.init.body))).toEqual({ anywhere: true });
    const disabled = await run('/remote-access anywhere off', switched('off', false));
    expect(disabled.text).toContain('state=off');
    for (const failed of [Response.json(access), Response.json({}), switched('running', false)]) {
      expect((await run('/remote-access anywhere on', failed)).text).toMatch(/unconfirmed.*\/remote-access status/i);
    }
    expect((await run('/remote-access lan off', Response.json(access))).text).toMatch(/unconfirmed/i);
  });

  it('names own addresses and says when Anywhere stops, without the sign-in link', async () => {
    const at = (days: number) => Math.floor(Date.now() / 1000) + days * 86400 - 60;
    const status = async (anywhere: object, own: unknown = ['https://agent.example.com']) => (await run('/remote-access status',
      Response.json({ ...access, own, anywhere: { on: true, address: 'https://device.invalid', login_url: secret, ...anywhere } }))).text;
    const soon = await status({ state: 'running', expires: at(12) });
    expect(soon).toContain('Own address: https://agent.example.com');
    expect(soon).toMatch(/stops in 12 days\. Sign in again/);
    expect(await status({ state: 'running', expires: at(100) })).not.toMatch(/stops/);
    expect(await status({ state: 'running', expires: null }, [])).not.toMatch(/stops|Own address/);
    expect(await status({ state: 'needs_login', address: null, expires: at(-1) })).toMatch(/Anywhere has stopped/);
    expect(await status({ state: 'running' }, ['https://agent.example.com/#token=' + secret])).not.toContain('Own address');
  });

  it('keeps filtered model lists and unresolved voice configuration distinct from malformed responses', async () => {
    const body = { models: [model, { ...model, provider: 'other' }], providers: { acme: { key: secret } } };
    const models = await run('/models acme', Response.json(body));
    expect(models.text).toContain('acme/fast');
    expect(models.text).not.toContain('other');
    expect((await run('/models xyz', Response.json(body))).text).toContain('No enabled models matched.');
    const voice = { engine: 'auto', language: 'zh', model: '', resolved_engine: 'local', resolved_model: 'tiny', engines: [secret] };
    expect((await run('/voice', Response.json(voice))).text).toContain('Model: tiny');
    const off = await run('/voice', Response.json({ ...voice, resolved_engine: null, resolved_model: '' }));
    expect(off.text).toContain('unavailable');
    expect(off.text).toContain('Language: zh');
    expect(off.text).not.toContain('read aloud');
    const reads = async (provider: string) => (await run('/voice', Response.json({ ...voice, speech: { provider } }))).text;
    expect(await reads('elevenlabs')).toContain('Replies are read aloud with elevenlabs.');
    expect(await reads('none')).toContain('the system voice of the App and the browser');
  });

  it.each([
    ['/scheduler', { tasks: [task] }], ['/scheduler', [{ ...task, enabled: 'yes' }]],
    ['/gateway', { text: 'status exists', model: '', accounts: [] }],
    ['/gateway', { model: '', accounts: [] }],
    ['/gateway', { text: 'bad' }], ['/gateway', { text: '', model: '', accounts: [null] }],
    ['/gateway quotas', { object: 'list', data: [{ provider: 'acme', limits: [{}] }], search: [] }],
    ['/voice', { engine: 'auto' }], ['/voice', { engine: 'auto', resolved_engine: 1, language: 'zh', model: '' }],
    ['/models', { models: [model, null] }], ['/models acme', { models: {} }],
    ['/remote-access status', { ...access, lan: { on: 'on' } }],
    ['/remote-access status', { ...access, anywhere: { on: false, state: 'running', address: 'https://device.invalid' } }],
    ['/remote-access status', { ...access, lan: { on: true, address: 'https://device.invalid/#token=' + secret } }],
    ['/remote-access status', { ...access, lan: { on: true, address: 'http://user:' + secret + '@device.invalid' } }],
  ] as const)('reports malformed %s data without a false empty result', async (line, body) => {
    expect((await run(line, Response.json(body))).text).toMatch(/failed.*invalid/i);
  });

  it('handles empty, non-JSON, null and scalar responses without claiming a successful read', async () => {
    for (const response of [new Response(''), new Response(secret), Response.json(null), Response.json(false)]) {
      expect((await run('/models', response)).text).toMatch(/failed.*invalid/i);
    }
  });

  it('separates explicit rejection from unknown write outcomes, with a bounded request and no secret echoes', async () => {
    const invalid = await run('/scheduler enable t1', Response.json({
      error: { code: 'INVALID_ARGUMENT', message: secret },
    }, { status: 400 }));
    expect(invalid.text).toMatch(/rejected.*400.*INVALID_ARGUMENT/i);
    expect(invalid.init.signal).toBeInstanceOf(AbortSignal);
    const taken = await run('/remote-access lan on', Response.json({ detail: 'lan_port_taken' }, { status: 409 }));
    expect(taken.text).toMatch(/rejected.*409.*lan_port_taken/i);
    for (const failed of [new Response(secret, { status: 503 }), new Response(''), Response.json(null),
      Response.json(task, { status: 202 }), new Error(secret)]) {
      expect((await run('/scheduler enable t1', failed)).text).toMatch(/unconfirmed.*\/scheduler list/i);
    }
    const denied = await run('/models', Response.json({ detail: secret }, { status: 403 }));
    expect(denied.text).toContain('HTTP 403');
  });
});

it('renders production Worker shapes in the interactive terminal without forwarding commands to chat', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'ink-command-status-'));
  vi.stubEnv('OPENPROGRAM_STATE_DIR', dir);
  const fetch = vi.fn(async (request: string, _init: RequestInit) => {
    switch (request.slice(base.length)) {
      case '/api/scheduler/tasks': return Response.json([task]);
      case '/api/scheduler/tasks/t1': return Response.json(task); // A disable that did not take effect.
      case '/api/models/enabled': return Response.json({ models: [model] });
      case '/gateway/openai/v1/openprogram/statusline?format=json':
        return Response.json({ text: secret, model: 'selected-model', accounts: [] });
      case '/api/voice/status':
        return Response.json({ engine: 'auto', language: 'zh', model: '', resolved_engine: 'local', resolved_model: 'tiny' });
      case '/api/auth/remote-access':
        return Response.json({ ...access, anywhere: { on: true, state: 'needs_login', login_url: secret } });
      default: return Response.json({}, { status: 404 });
    }
  });
  vi.stubGlobal('fetch', fetch);
  const send = vi.fn();
  const client = {
    send, sendNow: send, hasCapability: () => true, getState: () => 'connected',
    on: () => () => {}, onState: (cb: (state: string) => void) => { cb('connected'); return () => {}; },
  } as unknown as BackendClient;
  const view = renderWithKeys(createElement(REPL, { client, altScreen: false }));
  try {
    for (const [line, expected] of [
      ['/scheduler list', 'Hourly'], ['/scheduler disable t1', 'unconfirmed'], ['/models acme', 'acme/fast'],
      ['/gateway status', 'selected-model'], ['/voice', 'tiny'], ['/remote-access anywhere on', 'needs_login'],
    ] as const) {
      const start = view.frames.length;
      await view.type(line);
      await view.type(KEYS.enter);
      await view.settle();
      const text = stripAnsi(view.frames.slice(start).join(''));
      expect(text).toContain(expected);
      expect(text).not.toContain(secret);
    }
    expect(send.mock.calls.some(([frame]) => frame.action === 'chat')).toBe(false);
    expect(fetch.mock.calls.filter(([, init]) => init?.method === 'PUT')).toHaveLength(1);
    expect(fetch.mock.calls.filter(([, init]) => init?.method === 'PATCH')).toHaveLength(1);
  } finally {
    view.unmount();
    rmSync(dir, { recursive: true, force: true });
  }
});

it('times out an incomplete acknowledgement without automatically repeating the write', async () => {
  const controller = new AbortController();
  const expiry = vi.spyOn(AbortSignal, 'timeout').mockReturnValue(controller.signal);
  const fetch = vi.fn(async (_request: string, init: RequestInit) => ({
    status: 200, ok: true, json: () => new Promise((_, reject) => {
      init.signal!.addEventListener('abort', () => reject(new Error(secret)));
    }),
  }));
  vi.stubGlobal('fetch', fetch);
  const pushSystem = vi.fn();
  const client = {} as BackendClient;
  expect(handleDomainSlash('/remote-access lan off', { client, pushSystem, openPicker: vi.fn(), submitGoal: vi.fn() })).toBe(true);
  await new Promise<void>(resolve => setImmediate(resolve));
  expect(expiry).toHaveBeenCalledWith(20_000);
  expect(pushSystem).not.toHaveBeenCalled();
  controller.abort();
  await new Promise<void>(resolve => setImmediate(resolve));
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(pushSystem).toHaveBeenCalledOnce();
  expect(pushSystem.mock.calls[0]![0]).toMatch(/unconfirmed.*timed out.*\/remote-access status/i);
  expect(pushSystem.mock.calls[0]![0]).not.toContain(secret);
});

it('never changes a setting when the command does not specify a single target', () => {
  const fetch = vi.fn(async () => Response.json({}));
  vi.stubGlobal('fetch', fetch);
  const client = {} as BackendClient;
  for (const line of ['/scheduler enable', '/scheduler disable t1 t2', '/scheduler enable ..', '/remote-access lan on off']) {
    const pushSystem = vi.fn();
    expect(handleDomainSlash(line, { client, pushSystem, openPicker: vi.fn(), submitGoal: vi.fn() })).toBe(true);
    expect(pushSystem).toHaveBeenCalledWith(expect.stringMatching(/Usage/));
  }
  expect(fetch).not.toHaveBeenCalled();
});
