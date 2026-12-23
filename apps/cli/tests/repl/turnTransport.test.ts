import { afterEach, describe, expect, it, vi } from 'vitest';
import { BackendClient, type ConnectionState } from '../../src/ws/client.js';
import type { ChatCommand } from '../../src/ws/wire.generated.js';
import type { SentMessage } from '../../src/screens/repl/sentMessage.js';
import { TurnLifecycle } from '../../src/screens/repl/turnLifecycle.js';

const sockets = vi.hoisted(() => [] as Array<{
  emit: (type: string, ...args: unknown[]) => void;
  sent: string[];
}>);
vi.mock('ws', async () => {
  const { EventEmitter } = await import('node:events');
  return {
    default: class FakeSocket extends EventEmitter {
      static OPEN = 1;
      readyState = 1;
      sent: string[] = [];
      constructor() { super(); sockets.push(this); }
      send(data: string) { this.sent.push(data); }
      close() { this.readyState = 3; this.emit('close'); }
    },
  };
});
afterEach(() => {
  sockets.length = 0;
  vi.useRealTimers();
});

describe('admission window', () => {
  const request = { sessionId: 's', requestId: 'r' };
  const chat: ChatCommand = { action: 'chat', text: 'original', session_id: 's', client_request_id: 'r' };
  const message = (): SentMessage => ({
    frame: chat, text: 'original', attachments: [], rowId: 'u', attempts: 1, lost: false, waitingSince: Date.now(),
  });
  it('does not extend the wait or retry more than once', () => {
    vi.useFakeTimers();
    const turn = new TurnLifecycle();
    const write = vi.fn(() => true);
    const recover = vi.fn();
    turn.submit(request, write, recover, message());
    vi.advanceTimersByTime(110_000);
    turn.retryPending(400);
    vi.advanceTimersByTime(500);
    turn.retryPending(500);
    vi.advanceTimersByTime(9_499);
    expect(write).toHaveBeenCalledTimes(2);
    expect(turn.overdue(true)).toBe(false);
    vi.advanceTimersByTime(1);
    // Right after a sleep nobody can tell whether the connection still exists.
    expect(turn.overdue(false)).toBe(false);
    expect(turn.overdue(true)).toBe(true);
    turn.reject('unconfirmed');
    expect(recover).toHaveBeenCalledExactlyOnceWith('unconfirmed');
    expect(turn.busy).toBe(false);
    expect(vi.getTimerCount()).toBe(0);
  });

  it('never replays a pending chat across explicit replacement of the transport', () => {
    vi.useFakeTimers();
    const turn = new TurnLifecycle();
    const client = new BackendClient('ws://invalid.invalid');
    const states: ConnectionState[] = [];
    const events = vi.fn();
    client.on(events);
    client.onState(s => { states.push(s); if (s === 'disconnected') turn.disconnected('s'); });
    const recover = vi.fn();
    const sent = message();
    expect(client.sendNow(chat)).toBe(false);
    client.connect();
    const first = sockets[0]!;
    first.emit('open');
    turn.submit(request, () => client.sendNow(chat), recover, sent);
    turn.retryPending(500);
    client.connect();
    const second = sockets[1]!;
    second.emit('open');
    first.emit('message', JSON.stringify({ type: 'running_task_clear', data: { session_id: 's' } }));
    first.emit('close');
    vi.advanceTimersByTime(800);
    expect(events).not.toHaveBeenCalled();
    expect(first.sent).toEqual([JSON.stringify(chat)]);
    expect(second.sent).toEqual([]);
    // The next Worker has not said that it recognises a repeat.
    expect(sent.lost).toBe(true);
    expect(turn.busy).toBe(true);
    turn.reject('unconfirmed');
    expect(recover).toHaveBeenCalledExactlyOnceWith('unconfirmed');
    expect(states).toEqual(['connecting', 'connected', 'disconnected', 'connecting', 'connected']);
    expect(sockets).toHaveLength(2);
    client.close();
    expect(client.getState()).toBe('disconnected');
    expect(vi.getTimerCount()).toBe(0);
  });
});
