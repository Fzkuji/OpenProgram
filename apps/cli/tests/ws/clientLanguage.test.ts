/** The Worker answers in the language of the interface: it is told at the connection, and again after a change. */
import type { IncomingMessage } from 'node:http';
import type { AddressInfo } from 'node:net';
import { afterEach, expect, it, vi } from 'vitest';
import { WebSocketServer } from 'ws';
import { setLanguage } from '../../src/i18n.js';
import { BackendClient } from '../../src/ws/client.js';

let server: WebSocketServer;
let client: BackendClient;

afterEach(async () => {
  setLanguage('en');
  vi.unstubAllEnvs();
  client.close();
  for (const socket of server.clients) socket.terminate();
  await new Promise((resolve) => server.close(resolve));
});

it('names it in the handshake, and with the first command after a change', async () => {
  server = new WebSocketServer({ port: 0, host: '127.0.0.1' });
  await new Promise((resolve) => server.once('listening', resolve));
  const url = `ws://127.0.0.1:${(server.address() as AddressInfo).port}/ws`;
  vi.stubEnv('OPENPROGRAM_WS', url);
  vi.stubEnv('OPENPROGRAM_BACKEND_URL', '');
  vi.stubEnv('OPENPROGRAM_BACKEND_TOKEN', 'token');
  const handshakes: (string | undefined)[] = [];
  const frames: Array<Record<string, unknown>> = [];
  server.on('connection', (socket, request: IncomingMessage) => {
    handshakes.push(request.headers['accept-language']);
    socket.on('message', (raw) => frames.push(JSON.parse(String(raw)) as Record<string, unknown>));
  });
  setLanguage('zh');
  client = new BackendClient(url);
  client.connect();
  await vi.waitFor(() => expect(client.getState()).toBe('connected'));
  const load = (id: string) => client.send({ action: 'load_session', session_id: id, request_id: id });
  load('a');
  setLanguage('en');
  client.send({ action: 'execution.replay', execution_id: 'e', after_sequence: 0 });
  load('b');
  load('c');
  await vi.waitFor(() => expect(frames).toHaveLength(4));
  expect(handshakes).toEqual(['zh']);
  expect(frames.map((frame) => frame['language'])).toEqual([undefined, undefined, 'en', undefined]);
});
