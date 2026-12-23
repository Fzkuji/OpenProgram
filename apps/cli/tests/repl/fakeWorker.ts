import { createServer, type Server } from 'http';
import type { AddressInfo } from 'net';
import { WebSocketServer, type WebSocket } from 'ws';

export type Frame = Record<string, any>;

/**
 * A Worker that can stop and start again on the same port. Each start is a
 * new process to the client: `received` holds only what this one was sent.
 * REST requests are answered 404, so nothing reaches a real Worker.
 */
export class FakeWorker {
  received: Frame[] = [];
  onFrame: (frame: Frame, send: (reply: Frame) => void) => void = () => {};
  /** What this Worker says on every connection before it reads a command. */
  greeting: Frame[] = [];
  private http: Server | null = null;
  private wss: WebSocketServer | null = null;
  private port = 0;

  async start(): Promise<void> {
    this.received = [];
    this.http = createServer((_request, response) => { response.statusCode = 404; response.end(); });
    this.wss = new WebSocketServer({ server: this.http });
    this.wss.on('connection', (socket) => {
      for (const frame of this.greeting) socket.send(JSON.stringify(frame));
      socket.on('message', (raw) => {
        const frame = JSON.parse(String(raw)) as Frame;
        this.received.push(frame);
        this.onFrame(frame, (reply) => socket.send(JSON.stringify(reply)));
      });
    });
    await new Promise<void>((resolve) => this.http!.listen(this.port, '127.0.0.1', resolve));
    this.port = (this.http.address() as AddressInfo).port;
  }

  /** The connections stay open, but nothing on them is read or answered. */
  freeze(): void {
    for (const socket of this.wss?.clients ?? []) socket.pause();
  }

  /** Close every connection; the client connects again. */
  drop(): void {
    for (const socket of this.wss?.clients ?? []) socket.terminate();
  }

  async stop(): Promise<void> {
    this.drop();
    this.wss?.close();
    this.http?.closeAllConnections();
    await new Promise<void>((resolve) => { if (this.http) this.http.close(() => resolve()); else resolve(); });
    this.wss = null;
    this.http = null;
  }

  send(frame: Frame): void {
    for (const socket of this.wss?.clients ?? []) (socket as WebSocket).send(JSON.stringify(frame));
  }

  sent(action: string): Frame[] {
    return this.received.filter((frame) => frame.action === action);
  }

  get wsUrl(): string { return `ws://127.0.0.1:${this.port}/ws`; }
  get httpUrl(): string { return `http://127.0.0.1:${this.port}`; }
}
