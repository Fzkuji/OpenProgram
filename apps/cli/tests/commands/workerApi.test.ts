/** Requests to the Worker whose answer takes longer than Node's `fetch` waits. */
import { createServer, type IncomingMessage } from 'node:http';
import type { AddressInfo } from 'node:net';
import { afterEach, expect, it, vi } from 'vitest';
import { FETCH_LIMIT_MS } from '../../src/utils/backend.js';
import { workerJson } from '../../src/utils/workerApi.js';

afterEach(() => { vi.unstubAllGlobals(); vi.unstubAllEnvs(); });

const long = { method: 'POST', body: { a: 1 }, timeoutMs: FETCH_LIMIT_MS * 4 };

async function serving(status: number, answer: object | null, use: (seen: { request: IncomingMessage; body: string }[]) => Promise<void>) {
  const seen: { request: IncomingMessage; body: string }[] = [];
  const server = createServer((request, response) => {
    let body = '';
    request.on('data', (part) => { body += part; });
    request.on('end', () => {
      seen.push({ request, body });
      if (!answer) return;
      response.statusCode = status;
      response.end(JSON.stringify(answer));
    });
  });
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
  vi.stubEnv('OPENPROGRAM_BACKEND_URL', `http://127.0.0.1:${(server.address() as AddressInfo).port}`);
  vi.stubEnv('OPENPROGRAM_BACKEND_TOKEN', 'test-token');
  // What `fetch` does after its 300 seconds.
  vi.stubGlobal('fetch', vi.fn(async () => { throw new TypeError('fetch failed'); }));
  try { await use(seen); } finally { server.closeAllConnections(); server.close(); }
}

it('does not send a request with a longer limit through fetch', () => serving(200, { id: '备份' }, async (seen) => {
  expect(await workerJson('/api/backups', long)).toEqual({ id: '备份' });
  expect(seen[0]).toMatchObject({ body: '{"a":1}', request: { method: 'POST', url: '/api/backups', headers: { 'content-type': 'application/json', authorization: 'Bearer test-token' } } });
  expect(fetch).not.toHaveBeenCalled();
}));

it('keeps the reason of a refusal, and ends when it is asked to', async () => {
  await serving(409, { error: 'a backup runs' }, async () => {
    await expect(workerJson('/api/backups', long)).rejects.toMatchObject({ status: 409, message: 'a backup runs' });
  });
  await serving(200, null, async (seen) => {
    const asked = new AbortController();
    const answer = workerJson('/api/backups', { ...long, signal: asked.signal });
    const refused = expect(answer).rejects.toMatchObject({ code: 'disconnected' });
    await vi.waitFor(() => expect(seen).toHaveLength(1));
    asked.abort();
    await refused;
  });
});
