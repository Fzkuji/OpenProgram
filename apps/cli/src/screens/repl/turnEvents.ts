/** Reconcile the foreground turn independently of job and transcript rendering. */
import type { Dispatch, SetStateAction } from 'react';
import type { BackendClient, ChatResponseData, WsEnvelope } from '../../ws/client.js';
import type { ChatRefusal, TurnError } from '../../ws/wire.generated.js';
import type { TranscriptRows } from './transcriptRows.js';
import type { Activity } from './types.js';
import { terminalStatus, type TurnLifecycle } from './turnLifecycle.js';
import { sendAnswer } from './sendRefusal.js';
import { refused, runningActivity } from './sentMessage.js';
import type { useTurnQueue } from './useTurnQueue.js';
import { offSelectedBranch } from './wsHandlers/handleChatResponse.js';
import { tr } from '../../i18n.js';

interface RunningTaskEnvelopeCtx {
  conversationId?: string;
  turn: TurnLifecycle;
  setActivity: Dispatch<SetStateAction<Activity | null>>;
  transcript: Pick<TranscriptRows, 'close'>;
  finishTurn: () => void;
}

/** A refusal can be the only surviving record of a terminal transition.
 * Other commands may update the jobs view but cannot settle this Stop. */
export function handleCommandSnapshot(
  ev: Extract<WsEnvelope, { type: 'execution.command.updated' }>,
  ctx: RunningTaskEnvelopeCtx,
): void {
  const command = ev.command ?? ev.data?.command;
  const snapshot = command?.latest_snapshot;
  const stop = ctx.turn.stop.commandId;
  if (command?.status !== 'rejected' || !snapshot
    || (stop && command.command_id !== stop)
    || (command.execution_id && command.execution_id !== ctx.turn.executionId)) return;
  if (terminalStatus(snapshot.status)
    && (!stop || !Number.isSafeInteger(snapshot.status_version))) return;
  if (ctx.turn.observe(snapshot) && terminalStatus(snapshot.status)) {
    ctx.transcript.close();
    ctx.finishTurn();
  }
}

export function handleRunningTaskEnvelope(
  ev: WsEnvelope,
  ctx: RunningTaskEnvelopeCtx,
  reload?: (sessionId: string) => void,
): boolean {
  if (ev.type !== 'running_task' && ev.type !== 'running_task_clear' && ev.type !== 'run_state') return false;
  const sid = ctx.conversationId;
  if (!sid || ev.data.session_id !== sid || offSelectedBranch(ev.data.branch_id, sid)) return true;
  const turn = ctx.turn;
  if (ev.type === 'running_task_clear') {
    if (turn.clears(ev.data)) {
      ctx.transcript.close();
      ctx.finishTurn();
    }
    return true;
  }
  if (ev.type === 'run_state') {
    if (!turn.takeSnapshot(ev.data.request_id) || turn.pending) return true;
    // The snapshot has consumed the probe. Never leave its owner waiting
    // for a second reply to the same read, or mistake ambiguity for idle.
    if (ev.data.restart_undecided || typeof ev.data.run_active !== 'boolean'
      || (ev.data.run_active && !ev.data.run_task?.execution_id)
      || !turn.ordered(ev.data.run_seq)) {
      reload?.(sid);
      return true;
    }
    if (ev.data.run_active === false && turn.busy) {
      ctx.transcript.close();
      ctx.finishTurn();
    }
    if (!ev.data.run_active || !ev.data.run_task) return true;
    // Reconnecting can skip both the previous clear and a new admission.
    // The ordered read describes the actual current slot.
    if (ev.data.run_task.execution_id && turn.executionId && ev.data.run_task.execution_id !== turn.executionId) {
      ctx.transcript.close();
      ctx.finishTurn();
    }
  }
  if (ev.type === 'running_task' && turn.isSucceeded(ev.data)) {
    ctx.transcript.close();
    ctx.finishTurn();
  }
  const task = ev.type === 'run_state' ? { ...ev.data.run_task, session_id: sid } : ev.data;
  if (turn.running(task)) {
    ctx.setActivity(runningActivity);
  }
  return true;
}

/** An answer to a message that was written while something ran on its branch. The turn shown is not its turn. */
export function handleQueuedSend(ev: WsEnvelope, c: RunningTaskEnvelopeCtx & {
  inFlight: ReturnType<typeof useTurnQueue>['inFlight']; pushSystem: (text: string) => void;
}): boolean {
  const { inFlight, turn } = c;
  if (ev.type === 'error' || ev.type === 'action_error' || ev.type === 'operation_error') {
    const flight = inFlight.find(ev.type === 'error' ? ev.request_id : ev.data?.request_id);
    const answer = flight && sendAnswer(ev, flight.send, flight.transmission, flight.isRepeat);
    if (!answer) return false;
    if (answer.refused) {
      inFlight.refused(flight.send.requestId);
      c.pushSystem(tr(`${answer.refused} It is back in the input.`, `${answer.refused} 消息已放回输入框。`));
    } else inFlight.again(flight.send.requestId, { delivery: 'unconfirmed' });
    return true;
  }
  if (ev.type !== 'chat_ack' && ev.type !== 'chat_waiting' && ev.type !== 'chat_response') return false;
  const { data } = ev;
  const flight = 'client_request_id' in data ? inFlight.find(data.client_request_id) : undefined;
  if (!flight || data.session_id !== flight.send.sessionId) return false;
  const id = flight.send.requestId;
  const isShown = data.session_id === c.conversationId && !('branch_id' in data && offSelectedBranch(data.branch_id, c.conversationId));
  if (ev.type === 'chat_waiting') {
    inFlight.done(id);
  } else if (ev.type === 'chat_ack') {
    // Its branch had become free on the way.
    inFlight.done(id);
    if (!isShown || turn.pending || turn.executionId === ev.data.execution_id) return true;
    if (turn.busy) {
      c.transcript.close();
      c.finishTurn();
    }
    if (turn.running(ev.data)) c.setActivity(runningActivity);
  } else if (ev.data.type === 'local_command') {
    inFlight.done(id);
    if (isShown && ev.data.content) c.pushSystem(tr(ev.data.content, ev.data.content_zh || ev.data.content));
  } else if (ev.data.type === 'error') {
    const { code, content } = ev.data;
    if (code === 'request_admitted' || code === 'request_withdrawn') inFlight.done(id);
    else if (code === 'run_active') inFlight.again(id, { after: turn.executionId ?? 'operation' });
    else if (code === 'request_conflict') inFlight.again(id, { delivery: 'conflict', retry: undefined });
    else if (code === 'request_pending') {
      setTimeout(() => inFlight.again(id), Math.max(100, Number((ev.data as ChatRefusal).retry_after_ms) || 1000)).unref?.();
    } else if ((ev.data as TurnError).machine_id) {
      // Another computer's turn that failed on its way back may have started.
      inFlight.again(id, { delivery: 'unconfirmed' });
      c.pushSystem(`${content || code}`);
    } else {
      inFlight.refused(id);
      c.pushSystem(refused(String(content || code || tr('the Worker refused it.', 'Worker 拒绝了请求。'))));
    }
  } else return false;
  return true;
}

const RECEIPTS = new Set(['request_admitted', 'request_pending', 'request_conflict', 'send_not_saved']);
const isReceipt = (data: ChatResponseData): data is ChatRefusal => data.type === 'error' && RECEIPTS.has(data.code ?? '');

/** A durable receipt answers a send. A separate run snapshot answers
 * which execution, if any, still occupies the selected branch. */
export function handleAdmission(
  data: ChatResponseData,
  c: RunningTaskEnvelopeCtx & { client: BackendClient; identifyAdmittedBranch: (sid: string, branch?: string) => void },
  reload: (sessionId: string, notice?: string, refresh?: boolean) => void,
): boolean {
  if (!isReceipt(data)) return false;
  const { turn, client } = c;
  if (!turn.matchesRequest(data)) return true;
  if (data.code === 'send_not_saved') {
    const reason = refused(data.content || tr('The first attempt was not saved.', '首次尝试未保存。'));
    if (turn.notSaved(data, reason) && turn.waitingForView && data.session_id) reload(data.session_id, reason);
  } else if (data.code === 'request_pending') {
    turn.retryPending(data.retry_after_ms);
  } else if (data.code === 'request_conflict') {
    turn.reject('conflict');
    if (turn.waitingForView && data.session_id) reload(data.session_id);
  } else if (typeof data.original_msg_id === 'string' && data.original_msg_id
    && data.session_id && typeof data.execution_id === 'string' && data.execution_id) {
    const repeated = turn.repeatedOnReconnect;
    if (!turn.receipt({ ...data, msg_id: data.original_msg_id })) return true;
    if (repeated) turn.viewed();
    c.identifyAdmittedBranch(data.session_id, data.admitted_branch_id);
    if (repeated) {
      reload(data.session_id);
    } else if (terminalStatus(data.status) && Number.isSafeInteger(data.status_version) && data.status_version! >= 0) {
      c.transcript.close();
      c.finishTurn();
      reload(data.session_id, undefined, true);
    } else {
      const sid = data.session_id;
      const requestId = turn.requestSnapshot(() => reload(sid));
      if (requestId) client.send({ action: 'get_run_state', session_id: data.session_id, request_id: requestId });
    }
  } else {
    turn.reject('unconfirmed');
  }
  return true;
}
