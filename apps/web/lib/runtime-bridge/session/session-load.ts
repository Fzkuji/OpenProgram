import { adoptCheckedOutBranch, pendingBranchSettings } from "@/lib/agents/branch-settings";
import { flushTextFrames } from "@/lib/net/ws/text-frames";
import { createSessionLoads, type SessionRead, type SessionReadStatus } from '@/lib/net/ws/session-load';
import { markConversationArrived } from '@/lib/net/startup-ready';
import { useSessionStore } from '@/lib/session-store';
import { getSocket } from '../state';

function status(id: string, value: SessionReadStatus | null) {
  if (value === 'ready' || value === 'error') markConversationArrived(id);
  useSessionStore.getState().setTranscriptReadStatus(id, value);
}
function createOwner(socket: WebSocket) {
  return createSessionLoads({
    beforeRead: pendingBranchSettings,
    send: request => {
      if (socket !== getSocket() || socket.readyState !== WebSocket.OPEN) throw new Error('Disconnected');
      socket.send(JSON.stringify(request));
    },
    status: (id, value) => { if (getSocket() === socket) status(id, value); }, requestId: () => crypto.randomUUID(),
  });
}
const owners = new WeakMap<WebSocket, ReturnType<typeof createOwner>>();
function owner(socket: WebSocket) {
  let value = owners.get(socket);
  if (!value) { value = createOwner(socket); owners.set(socket, value); }
  return value;
}
export function requestSessionLoad(payload: SessionRead, invalidate = false): boolean {
  const socket = getSocket();
  if (!socket || socket.readyState !== WebSocket.OPEN) { status(payload.session_id, 'disconnected'); return false; }
  return owner(socket).request(payload, invalidate);
}
/** The Worker confirmed a switch to another branch, over the socket or over
 *  HTTP. The page holds its sends and permission writes back until the read
 *  written here says which branch that is and what is allowed on it. */
export function followCheckout(sessionId: string, reply: unknown): void {
  adoptCheckedOutBranch(sessionId, reply);
  const socket = getSocket();
  // The next connection reads the conversation when it opens.
  if (socket?.readyState !== WebSocket.OPEN) { status(sessionId, 'disconnected'); return; }
  owner(socket).restart({ action: 'load_session', session_id: sessionId });
}
/** Existing command helpers route reads here; all other commands keep their original delivery. */
export function sendRuntimeCommand(payload: unknown): boolean {
  const request = payload as Record<string, unknown> | null;
  if (request?.action === 'load_session' && typeof request.session_id === 'string') {
    return requestSessionLoad(request as SessionRead, true);
  }
  const socket = getSocket();
  if (!socket || socket.readyState !== WebSocket.OPEN) return false;
  socket.send(JSON.stringify(payload));
  return true;
}
export function acceptSessionLoad(socket: WebSocket, data: Record<string, unknown>, apply: (data: never) => void): boolean {
  const reads = owner(socket);
  const accepted = reads.accept(data, () => {
    flushTextFrames();
    apply(data as never);
  });
  if (!accepted) return false;
  if (accepted.next) reads.request(accepted.next);
  return true;
}
/** A repair or page read of a view, owned by this socket's reads: see createSessionLoads.exclusive. */
export function exclusiveSessionRead<R>(view: string, read: (signal: AbortSignal) => Promise<R>, skipped: R): Promise<R> {
  const socket = getSocket();
  return socket ? owner(socket).exclusive(view, read, skipped) : Promise.resolve(skipped);
}
/** Closing one view leaves this connection and the other views active. */
export function cancelViewReads(view: string): void {
  const socket = getSocket();
  if (socket) owners.get(socket)?.cancelViewReads(view);
}
/** Whether a repair or page read of the view is in flight on this socket. */
export function sessionReadBusy(view: string): boolean {
  const socket = getSocket();
  return socket ? owner(socket).busy(view) : false;
}
export function failSessionLoad(socket: WebSocket, data: { request_id?: unknown }) { return owner(socket).error(data); }
export function disposeSessionLoads(socket: WebSocket) { owners.get(socket)?.dispose(); }
