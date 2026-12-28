import { adoptCheckedOutBranch, pendingBranchSettings } from "@/lib/agents/branch-settings";
import { forgetPosition, positionHeld, staleHistoryRead } from "@/lib/chat/history/session-history";
import { selectedSendBranch } from "@/lib/chat/send/send-queue";
import type { WireTurn } from "@/lib/chat/transcript/model/history-window";
import { wholeTurns } from "@/lib/chat/transcript/model/resume";
import type { Turn } from "@/lib/chat/transcript/model/wire-types.generated";
import * as toast from "@/lib/format-utils/toast";
import { translateText } from "@/lib/i18n";
import { permissionSnapshotPatch } from "@/lib/session-store/permission-state";
import { flushTextFrames } from "@/lib/net/ws/text-frames";
import { showing } from '@/lib/net/ws/shown-conversations';
import { createSessionLoads, type SessionRead, type SessionReadStatus } from '@/lib/net/ws/session-load';
import { markConversationArrived } from '@/lib/net/startup-ready';
import { selectServerRows, useSessionStore } from '@/lib/session-store';
import { getSocket } from "@/lib/net/ws/socket";

function status(id: string, value: SessionReadStatus | null) {
  if (value === 'ready' || value === 'error') markConversationArrived(id);
  useSessionStore.getState().setTranscriptReadStatus(id, value);
}
/** The read, asking only for what changed when an earlier connection left the rows here. */
function comingBack(request: SessionRead): SessionRead {
  const id = request.session_id;
  flushTextFrames();
  const since = positionHeld(id, Object.values(selectServerRows(id)(useSessionStore.getState())));
  return since ? { ...request, since } : request;
}
/** The turns of a read with every row whole. Undefined when it says of rows
 *  that they are as they were and this view does not hold them, or when it is
 *  of another branch than they are. */
function turnsRead(data: Record<string, unknown>): WireTurn[] | undefined {
  const turns = (data.turns ?? []) as Turn[];
  if (!turns.some(turn => turn.rows.some(row => row.same || row.kept))) return turns as unknown as WireTurn[];
  const id = data.id as string;
  if ((data.active_branch_id ?? null) !== selectedSendBranch(id)) return undefined;
  return wholeTurns(turns, selectServerRows(id)(useSessionStore.getState())) as unknown as WireTurn[] | undefined;
}
function createOwner(socket: WebSocket) {
  return createSessionLoads({
    beforeRead: pendingBranchSettings,
    send: request => {
      if (socket !== getSocket() || socket.readyState !== WebSocket.OPEN) throw new Error('Disconnected');
      socket.send(JSON.stringify(showing(socket, comingBack(request))));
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
  toast.dismissToast?.(`checkout-${sessionId}`);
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
/** Another client may have changed the branch between checkout and this
 * read. Never let that silently resume the other branch's queued messages. */
function confirmsCheckout(id: string, data: Record<string, unknown>): boolean {
  const target = useSessionStore.getState().composerSettingsBySession?.[id];
  if (!target?.branchSettingsPending) return true;
  if (staleHistoryRead(id, data.window)) return false;
  const key = `checkout-${id}`;
  toast.dismissToast?.(key);
  const branch = data.active_branch_id;
  if (typeof branch !== "string" || !branch) return false;
  if (branch !== target.active_branch_id) {
    toast.showToast(translateText("The active branch changed. Queued messages are on hold.",
      "当前分支已改变，排队消息已暂停发送。"), {
      key, sessionId: id, tone: "warn",
      action: {
        label: translateText("Open active branch and resume", "打开当前分支并恢复发送"),
        run() {
          const current = useSessionStore.getState().composerSettingsBySession[id];
          if (current?.branchSettingsPending && current.pendingCheckout?.id === target.pendingCheckout?.id) {
            followCheckout(id, { active_branch_id: branch });
          }
        },
      },
    });
    return false;
  }
  const settings = data.settings as Record<string, unknown> | undefined;
  if (!settings) return false;
  if (permissionSnapshotPatch({}, { mode: settings.permission_mode, version: settings.permission_version })) return true;
  // A newer broadcast on this branch counts, but a snapshot kept from
  // before a same-branch checkout cannot confirm this read.
  return (target.permission_version ?? -1) > (target.pendingCheckout?.previousVersion ?? -1)
    && !!permissionSnapshotPatch({}, { mode: target.effective_permission, version: target.permission_version });
}

export function acceptSessionLoad(socket: WebSocket, data: Record<string, unknown>, apply: (data: never) => void): boolean {
  const reads = owner(socket);
  let applied = true;
  const accepted = reads.accept(data, () => {
    if (!confirmsCheckout(data.id as string, data)) return false;
    flushTextFrames();
    const turns = turnsRead(data);
    if (turns) apply({ ...data, turns } as never);
    else {
      forgetPosition(data.id as string);
      reads.request({ action: 'load_session', session_id: data.id as string });
      applied = false;
    }
  });
  if (!accepted || !applied) return false;
  if (accepted.next) reads.request(accepted.next);
  return true;
}
/** A repair or page read of a view, owned by this socket's reads: see createSessionLoads.exclusive. */
export function exclusiveSessionRead<R>(view: string, read: (signal: AbortSignal) => Promise<R>, skipped: R, newest = true): Promise<R> {
  const socket = getSocket();
  return socket ? owner(socket).exclusive(view, read, skipped, newest) : Promise.resolve(skipped);
}
/** Closing one view leaves this connection and the other views active. */
export function cancelViewReads(view: string): void {
  const socket = getSocket();
  if (socket) owners.get(socket)?.cancelViewReads(view);
}
/** Whether a read that brings the view's newest rows is under way on this socket. */
export function sessionReadBusy(view: string): boolean {
  const socket = getSocket();
  return socket ? owner(socket).busy(view) : false;
}
export function failSessionLoad(socket: WebSocket, data: { request_id?: unknown }) { return owner(socket).error(data); }
export function disposeSessionLoads(socket: WebSocket) { owners.get(socket)?.dispose(); }
