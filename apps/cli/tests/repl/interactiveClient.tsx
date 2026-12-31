/** The production REPL with an in-memory Worker: frames in, frames out, keys typed. */
import React from 'react';
import stripAnsi from 'strip-ansi';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, beforeEach, vi } from 'vitest';
import { KEYS, renderWithKeys } from '../keyHarness.js';
import { TranscriptServer } from './transcriptServer.js';
import { REPL } from '../../src/screens/REPL.js';
import type { BackendClient, ConnectionState, WsEnvelope, WsListener, WsRequest } from '../../src/ws/client.js';

/** A state directory of its own for each test, and no backend. */
export function temporaryState(): void {
  let stateDir: string;
  beforeEach(() => {
    stateDir = mkdtempSync(join(tmpdir(), 'op-cli-turn-'));
    vi.stubEnv('OPENPROGRAM_STATE_DIR', stateDir);
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 404 })));
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
    rmSync(stateDir, { recursive: true, force: true });
  });
}

export function interactive(session: string | null = 'selected', { loaded = true, altScreen = false } = {}) {
  const frames: Array<Record<string, unknown>> = [];
  const rows = new TranscriptServer();
  const listeners = new Set<WsListener>();
  const states = new Set<(state: ConnectionState) => void>();
  let state: ConnectionState = 'connected';
  let read: Extract<WsRequest, { action: 'load_session' }> | undefined;
  const send = (frame: WsRequest) => {
    if (frame.action === 'close_view') { rows.leave(frame.session_id); return; }
    if (frame.action === 'chat') rows.received(frame);
    if (frame.action === 'load_session') read = frame;
    frames.push(structuredClone(frame));
  };
  const client = {
    getState: () => state,
    hasCapability: () => true,
    send,
    sendNow: (frame: WsRequest) => {
      if (state !== 'connected') return false;
      send(frame);
      return true;
    },
    on: (callback: WsListener) => { listeners.add(callback); return () => listeners.delete(callback); },
    onState: (callback: (s: ConnectionState) => void) => {
      states.add(callback); callback(state); return () => states.delete(callback);
    },
  } as unknown as BackendClient;
  const view = renderWithKeys(<REPL client={client} initialConversation={session ?? undefined} altScreen={altScreen} />);
  const messages = (action: string) => frames.filter(frame => frame.action === action);
  const chats = () => messages('chat');
  const sendText = async (text: string) => { await view.type(text); await view.type(KEYS.enter); };
  const emit = (frame: object) => {
    const ev = frame as WsEnvelope;
    // Direct reads carry the request id echoed by the Worker. Explicit
    // mismatches and null ids model stale or uncorrelated replies.
    if (read && ev.type === 'session_loaded' && ev.data.id === read.session_id
      && ev.data.request_id === undefined && ev.data.active_branch_id !== undefined) {
      frame = { ...ev, data: { ...ev.data, request_id: read.request_id } };
    }
    if (read && ev.type === 'operation_error' && ev.data?.code === 'session_not_found'
      && ev.data.session_id === read.session_id && ev.data.request_id === undefined) {
      frame = { ...ev, data: { ...ev.data, request_id: read.request_id } };
    }
    if (read && 'data' in frame && (frame.data as { request_id?: string })?.request_id === read.request_id) {
      read = undefined;
    }
    for (const whole of rows.frames(frame)) for (const listener of listeners) listener(whole as WsEnvelope);
  };
  const reply = (data: object) => emit({ type: 'chat_response', data: { session_id: session, ...data } });
  const ack = (id: unknown, execution: string, version = 3) => emit({ type: 'chat_ack', data: {
    session_id: session, client_request_id: id, execution_id: execution, msg_id: 'user-' + execution, status_version: version,
  } });
  /** Type a message while a turn runs that this Worker does not keep, so that it goes out once the turn
   *  has ended. The attempt before that is not counted. */
  const sendAfterTurn = async (text: string) => {
    await sendText(text);
    const last = frames.at(-1);
    if (last?.action !== 'chat' || last.text !== text) return;
    frames.pop();
    reply({ type: 'error', code: 'run_active', client_request_id: last.client_request_id, msg_id: 'refused', content: 'busy' });
  };
  const connection = (value: ConnectionState) => {
    state = value;
    for (const listener of states) listener(value);
  };
  // The real Worker always names the selected branch, including null for a draft.
  if (loaded && session) emit({ type: 'session_loaded', data: {
    id: session, active_branch_id: null, messages: [], run_active: false, run_seq: 0,
  } });
  return { view, frames, messages, chats, sendText, sendAfterTurn, ack, reply, emit, connection };
}

type View = ReturnType<typeof renderWithKeys>;

/** What the terminal shows now, wrapped lines joined. */
export const screen = (view: View): string => {
  const before = view.frames.length;
  view.repaint();
  return drawn(view.frames.slice(before)).replace(/\s*[│\r\n]\s*/g, ' ');
};

/** Everything drawn so far, of which a later frame holds only the changes. */
export const output = (view: View): string => drawn(view.frames);

// Ink advances over blank cells with cursor motion.
const drawn = (frames: string[]): string =>
  stripAnsi(frames.join('').replace(/\x1b\[(\d*)C/g, (_, n) => ' '.repeat(Number(n || 1))));
