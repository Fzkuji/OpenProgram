/** Connecting an MCP server: the sign-in page while the request waits, services, and stopping the wait. */
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  cancelSignIn, connectServer, connectService, freeName, needsClient, needsToken, serverLine, serverText, serviceRequest, signInAgain, signInPage,
  type McpServer, type McpService,
} from '../../src/commands/mcpConnect.js';
import { longThroughFetch, workerRoutes } from '../workerRoutes.js';

afterEach(() => vi.unstubAllGlobals());

const server = (fields: Partial<McpServer> = {}): McpServer => ({ name: 'linear', enabled: true, ready: false, error: null, tool_count: 0, ...fields });
const service: McpService = {
  name: 'linear', title: 'Linear', description: { en: 'Issues.' }, type: 'http', url: 'https://mcp.linear.app/mcp', auth: { kind: 'oauth' },
};
const PAGE = 'https://linear.app/oauth/authorize?state=x';

describe('connectServer', () => {
  it('writes the sign-in page once while it waits, then how it ended', async () => {
    let finish!: (response: Response) => void;
    longThroughFetch();
    const looks: string[] = [];
    vi.stubGlobal('fetch', vi.fn((address: string, init: RequestInit = {}) => {
      if (init.method === 'POST') return new Promise<Response>((resolve) => { finish = resolve; });
      looks.push(address);
      return Promise.resolve(Response.json(server({ sign_in_url: PAGE })));
    }));
    const said: string[] = [];
    const done = connectServer('linear', { path: '/api/mcp/servers/linear/enable', method: 'POST' }, (text) => said.push(text), 'enabled', 5);
    await vi.waitFor(() => expect(looks.length).toBeGreaterThan(3));
    expect(said).toHaveLength(1);
    expect(said[0]).toContain(PAGE);
    expect(said[0]).toContain('/mcp cancel linear');
    expect(said[0]).toContain('/mcp finish linear');
    finish(Response.json(server({ ready: true, tool_count: 12 })));
    await done;
    expect(said[1]).toBe('MCP server linear enabled: ready, 12 tools.');
  });

  it('gives the reason of a failure, of the server or of the Worker', async () => {
    const said: string[] = [];
    workerRoutes({ 'POST /a': server({ error: 'needs_reauth', error_detail: 'the sign-in was refused' }), 'POST /b': { status: 409, detail: 'changed meanwhile' } });
    await connectServer('linear', { path: '/a', method: 'POST' }, (text) => said.push(text), 'added');
    await connectServer('linear', { path: '/b', method: 'POST' }, (text) => said.push(text), 'added');
    expect(said).toEqual([
      'MCP server linear did not connect: the sign-in was refused', 'MCP server linear was not added: changed meanwhile',
    ]);
  });

  it('is cancelled by the Worker, which is said once', async () => {
    longThroughFetch();
    let refuse!: (response: Response) => void;
    vi.stubGlobal('fetch', vi.fn((address: string, init: RequestInit = {}) => {
      if (init.method !== 'POST') return Promise.resolve(Response.json(server()));
      if (!address.endsWith('/auth/cancel')) return new Promise<Response>((resolve) => { refuse = resolve; });
      refuse(Response.json({ detail: 'changed' }, { status: 409 }));
      return Promise.resolve(Response.json({ removed: 'linear' }));
    }));
    const said: string[] = [];
    const say = (text: string) => { said.push(text); };
    const waiting = connectService(service, undefined, undefined, say);
    await cancelSignIn('linear', say);
    await waiting;
    expect(said).toEqual(['Stopped waiting for linear, which is removed again.']);
  });
});

it('a new sign-in is for a server that has one, and says when the present one stays', async () => {
  const said: string[] = [];
  const say = (text: string) => { said.push(text); };
  const oauth = { auth: { kind: 'oauth' }, ready: true, tool_count: 3 };
  workerRoutes({
    'GET /api/mcp/servers/linear': server(oauth),
    'POST /api/mcp/servers/linear/auth/reauth': server({ ...oauth, sign_in_error: 'the sign-in was refused' }),
    'GET /api/mcp/servers/local': server(),
  });
  await signInAgain('linear', say);
  await signInAgain('local', say);
  expect(said).toEqual([
    'MCP server linear keeps its present sign-in: the sign-in was refused', 'MCP server local has no sign-in in the browser.',
  ]);
});

describe('services', () => {
  it('take another name when a server of another address has theirs', () => {
    const name = freeName(service, [server(), server({ name: 'linear-2' })]);
    expect(name).toBe('linear-3');
    expect(serviceRequest(service, undefined, undefined, name).body).toMatchObject({ name, url: service.url });
  });

  const token: McpService = { ...service, token_page: 'https://example/tokens' };
  const own: McpService = { ...service, client: { maker: 'google', page: 'https://x', secret: 'required', redirect_address: 'http://127.0.0.1:1/callback', steps: [] } };

  it.each([
    ['a new one', undefined, undefined, 'POST', '/api/mcp/servers'],
    ['one switched off', server({ enabled: false }), undefined, 'POST', '/api/mcp/servers/linear/enable'],
    ['one signed out', server({ error: 'x', error_kind: 'needs_reauth' }), undefined, 'POST', '/api/mcp/servers/linear/auth/reauth'],
    ['one that failed', server({ error: 'x' }), undefined, 'POST', '/api/mcp/servers/linear/restart'],
    ['one with a new token', server({ error: 'x' }), 'secret', 'PATCH', '/api/mcp/servers/linear'],
  ] as const)('%s', (_name, held, given, method, path) => {
    expect(serviceRequest(service, held, given)).toMatchObject({ method, path });
  });

  it('asks for a token or a client only when none is stored or it was refused', () => {
    expect(needsToken(token, undefined)).toBe(true);
    expect(needsToken(token, server({ error: 'x', error_detail: 'HTTP 401 Unauthorized' }))).toBe(true);
    expect(needsToken(token, server({ error: 'x', error_detail: 'HTTP 503' }))).toBe(false);
    expect(needsToken(service, undefined)).toBe(false);
    expect(needsClient(own, undefined)).toBe(true);
    expect(needsClient(own, server({ auth: { client_id: 'c' } }))).toBe(false);
    expect(needsClient(own, server({ auth: { client_id: 'c' }, error_detail: 'the client ID or client secret was not accepted' }))).toBe(true);
    expect(serviceRequest(own, undefined, { client_of: 'gmail' }).body).toMatchObject({ auth: { kind: 'oauth', client_of: 'gmail' } });
  });
});

it('shows a page only when it is one, and the state of each server', () => {
  expect(signInPage('javascript:alert(1)')).toBeNull();
  expect(signInPage('https://user:pw@example.com')).toBeNull();
  expect(serverLine(server({ sign_in_url: PAGE }))).toBe(`… linear — waiting for a sign-in (0 tools)\n    sign in: ${PAGE}`);
  expect(serverLine(server({ enabled: false }))).toContain('✗ linear — disabled');
});

it('one server is shown with how it is reached, for whom and when it runs', () => {
  expect(serverText(server({
    name: 'files', standby: true, tool_count: 1, tools: ['read'], command: ['npx', 'files'], cwd: 'C:/work', keep_running: false,
    idle_limit_minutes: 30, call_limit_seconds: 300, projects: [{ id: 'p1', name: 'Site' }],
  }))).toBe([
    'MCP server: files', 'state: standby', 'command: npx files', 'folder: C:/work', 'projects: Site',
    'runs: when used; stopped after 30 minutes without use', 'tool timeout: 300 s', 'tools: read',
  ].join('\n'));
});
