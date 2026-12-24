import { afterEach, describe, expect, it, vi } from 'vitest';
import { announceHiddenSecrets, describeSecrets, REDACTION_USAGE, redactionCommand } from '../../src/commands/redactionCommand.js';
import type { BackendClient, WsEnvelope, WsListener } from '../../src/ws/client.js';

const row = {
  id: '3f9a1c2b', first: Date.now() / 1000, label: 'GitHub token', name: 'GH_TOKEN', place: 'tool_result', allowed: '',
};
const view = (secrets = [row]) => ({ enabled: true, secrets, project: { id: 'p', name: 'Shop' } });
const settle = () => new Promise((done) => setTimeout(done, 10));

function serve(answer: () => unknown, status = 200) {
  const calls: Array<[string, string, unknown]> = [];
  vi.stubGlobal('fetch', vi.fn(async (url: string | URL, init: RequestInit = {}) => {
    calls.push([init.method ?? 'GET', new URL(String(url)).pathname, init.body ? JSON.parse(String(init.body)) : null]);
    return new Response(JSON.stringify(answer()), { status });
  }));
  return calls;
}

afterEach(() => vi.unstubAllGlobals());

describe('/redaction', () => {
  it('lists what was hidden, by kind, name and place', async () => {
    const calls = serve(() => view());
    const said: string[] = [];
    redactionCommand('chat', [], (text) => said.push(text));
    await settle();
    expect(calls).toEqual([['GET', '/api/session/chat/hidden-secrets', null]]);
    expect(said[0]).toContain('3f9a1c2b  hidden  GitHub token GH_TOKEN, in a tool result');
  });

  it('lets the model see a value and hides it again', async () => {
    const calls = serve(() => view([{ ...row, allowed: 'project' }]));
    const said: string[] = [];
    redactionCommand('chat', ['show', '3f9a1c2b', 'project'], (text) => said.push(text));
    redactionCommand('chat', ['hide', '3f9a1c2b'], (text) => said.push(text));
    await settle();
    expect(calls.map((call) => call[2])).toEqual([{ allow: 'project' }, { allow: '' }]);
    expect(said[0]).toContain('shown in Shop');
  });

  it('answers a wrong use, a missing conversation and a failure', async () => {
    serve(() => ({ error: "No hidden value 'x'.", code: 'not_found' }), 404);
    const said: string[] = [];
    const push = (text: string) => said.push(text);
    redactionCommand('chat', ['show', 'x'], push);
    redactionCommand(undefined, [], push);
    redactionCommand('chat', ['hide', 'x'], push);
    await settle();
    expect(said).toEqual([REDACTION_USAGE(), '/redaction needs an active conversation.',
      "/redaction failed: No hidden value 'x'."]);
    expect(describeSecrets(view([]))).toMatch(/Nothing had to be hidden[^]*openprogram redaction add NAME/);
    expect(describeSecrets({ ...view(), enabled: false })).toMatch(/is off/);
  });
});

it('says once that a new secret was hidden, and nothing of older ones', async () => {
  let secrets = [{ ...row, id: 'old', name: 'OLD', first: 1 }];
  serve(() => view(secrets));
  let listener: WsListener = () => undefined;
  const client = {
    on: (cb: WsListener) => { listener = cb; return () => undefined; },
    onState: () => () => undefined, getState: () => 'connected',
  } as unknown as BackendClient;
  const said: string[] = [];
  const stop = announceHiddenSecrets(client, 'chat', (text) => said.push(text));
  await settle();
  expect(said).toEqual([]);
  secrets = [row, ...secrets];
  listener({ type: 'changed', topic: 'hidden_secrets' } as unknown as WsEnvelope);
  await settle();
  expect(said).toEqual(['Hidden from the model provider: GitHub token GH_TOKEN. /redaction shows and changes it.']);
  stop();
});
