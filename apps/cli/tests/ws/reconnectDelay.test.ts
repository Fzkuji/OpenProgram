/**
 * A connection that the Worker closes while it sends the conversation opens
 * like any other. Were the wait set back at every opening, the terminal would
 * ask for the same conversation five times a second.
 */
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { WebSocketServer, type WebSocket } from 'ws';
import type { AddressInfo } from 'node:net';
import { BackendClient } from '../../src/ws/client.js';

let server: WebSocketServer;
let client: BackendClient;
let openings: number[];

beforeEach(async () => {
  server = new WebSocketServer({ port: 0, host: '127.0.0.1' });
  await new Promise((resolve) => server.once('listening', resolve));
  openings = [];
  client = new BackendClient(`ws://127.0.0.1:${(server.address() as AddressInfo).port}`);
  client.onState((state) => {
    if (state === 'connected') client.send({ action: 'load_session', session_id: 's', request_id: 'r' });
  });
});

afterEach(async () => {
  client.close();
  for (const socket of server.clients) socket.terminate();
  await new Promise((resolve) => server.close(resolve));
});

/** Answers each load with `answer`, then closes the connection. */
async function waits(answer: (socket: WebSocket) => void, count: number): Promise<number[]> {
  server.on('connection', (socket) => {
    openings.push(performance.now());
    socket.send(JSON.stringify({ type: 'worker_capabilities', data: {} }));
    socket.on('message', () => {
      answer(socket);
      socket.close(1013, 'state_recovery_required');
    });
  });
  client.connect();
  await vi.waitFor(() => expect(openings.length).toBeGreaterThan(count), { timeout: 10_000, interval: 10 });
  return openings.slice(1, count + 1).map((at, index) => at - openings[index]!);
}

it('waits longer each time a load ends the connection', async () => {
  const [, second, third] = await waits(() => {}, 3);
  expect(second).toBeGreaterThanOrEqual(390);
  expect(third).toBeGreaterThanOrEqual(790);
});

it('starts again at the shortest wait once a load was answered', async () => {
  const answered = await waits((socket) => socket.send(JSON.stringify({ type: 'session_loaded', data: { id: 's' } })), 3);
  // Only an upper limit, and a busy machine is slow: the third wait would be 800 ms.
  expect(answered[2]).toBeLessThan(780);
});
