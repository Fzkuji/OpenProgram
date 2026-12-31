/** The foreground operation of the branch shown in the terminal.
 * Socket events can arrive before React commits. The send, its execution
 * and its Stop command must change together, independently of painting. */
import { randomUUID } from 'node:crypto';
import { SEND_ATTEMPTS, UNANSWERED_LIMIT_MS, type SentMessage } from './sentMessage.js';
import type { RunIdentity, WsEnvelope } from '../../ws/client.js';
import { sendAnswer, type SendAnswer } from './sendRefusal.js';
import type { PendingSend, StopState } from './cancelExecution.js';
import { tr } from '../../i18n.js';

export type TurnFrame = Partial<Omit<RunIdentity, 'session_id'>> & { session_id?: string | null };
/** How long a command that takes no turn, or a read of what runs, waits for its reply. */
const CONTROL_TIMEOUT_MS = 20_000;
const CONTROL_UNCONFIRMED = () => tr('Goal command unconfirmed. Check /goal status.', '目标命令未得到确认。请查看 /goal status。');
export type DeliveryIssue = 'unconfirmed' | 'conflict' | 'refused';
/** Writes the message to the connection under `requestId`, new for each transmission. */
type Transmit = (requestId: string) => boolean;
interface AdmissionWait {
  send: () => boolean;
  /** The `request_id` it was last written with: only an answer to it counts. */
  transmission?: string;
  message: SentMessage;
  stopRequested?: boolean;
  repeatedOnReconnect?: boolean;
  recover: (issue: DeliveryIssue, reason?: string) => void;
  retry?: ReturnType<typeof setTimeout>;
}

interface Owner {
  sessionId: string;
  requestId?: string;
  messageId?: string;
  replyId?: string;
  executionId?: string;
  version?: number;
  hydrated?: boolean;
  /** A queued receipt establishes an execution before its text is stored. */
  recoverIfUnsaved?: AdmissionWait['recover'];
}

export const terminalStatus = (status: unknown) =>
  status === 'completed' || status === 'failed' || status === 'interrupted'
  || status === 'cancelled' || status === 'error';

export class TurnLifecycle {
  /** `onAnswered` is told when the message that was sent has an answer, or none is waited for. */
  constructor(private readonly onAnswered: () => void = () => {}) {}

  private owner?: Owner;
  private admission?: AdmissionWait;
  private probe?: { id: string; timer: ReturnType<typeof setTimeout> };
  private reconnecting = false;
  private switching = false;
  private lostDraft?: string;
  private readonly controls = new Map<string, { session: string; timer: ReturnType<typeof setTimeout> }>();

  /** Reply-only commands may run while a turn owns Stop. They never
   * acquire its slot or enter the reconnect and turn retry queues. */
  submitControl(session: string, write: (id: string) => boolean, report: (text: string) => void): void {
    const id = 'control-' + randomUUID();
    const timer = setTimeout(() => {
      if (this.controls.delete(id)) report(CONTROL_UNCONFIRMED());
    }, CONTROL_TIMEOUT_MS);
    timer.unref?.();
    this.controls.set(id, { session, timer });
    if (!write(id)) {
      clearTimeout(timer);
      this.controls.delete(id);
      report(tr('Goal command not sent. Check the connection.', '目标命令未发送。请检查连接。'));
    }
  }

  /** Recognize even an expired request so a late answer never reaches
   * the active turn or another view. */
  controlReply(id: unknown, session: unknown, content: unknown, report: (text: string) => void): boolean {
    if (typeof id !== 'string' || !id.startsWith('control-')) return false;
    const pending = this.controls.get(id);
    if (pending && pending.session === session && typeof content === 'string') {
      clearTimeout(pending.timer);
      this.controls.delete(id);
      report(content);
    }
    return true;
  }

  /** An error about such a command, by the rule of a message: whether the
   * frame names one, answered or not. */
  controlRefused(frame: WsEnvelope, report: (text: string) => void): boolean {
    const id = frame.type === 'error' ? frame.request_id : (frame as { data?: { request_id?: unknown } }).data?.request_id;
    if (typeof id !== 'string' || !id.startsWith('control-')) return false;
    const control = this.controls.get(id);
    const answer = control && sendAnswer(frame, { sessionId: control.session, requestId: id }, id);
    if (control && answer) {
      clearTimeout(control.timer);
      this.controls.delete(id);
      report(answer.refused ?? CONTROL_UNCONFIRMED());
    }
    return true;
  }

  private clearControls(): void {
    for (const control of this.controls.values()) clearTimeout(control.timer);
    this.controls.clear();
  }

  get waitingForView(): boolean { return this.reconnecting; }
  get checkingOut(): boolean { return this.switching; }
  waitForView(): void { this.reconnecting = true; this.switching = false; }
  checkoutStarted(): void {
    this.clearControls();
    this.reconnecting = true;
    this.switching = true;
  }
  viewed(): void {
    this.reconnecting = false;
    this.switching = false;
    this.lostDraft = undefined;
  }

  lostProvisional(session: unknown): boolean {
    return !!this.lostDraft && session === this.lostDraft && this.reconnecting;
  }

  /** A send is never queued by the transport. Only this admission owns
   * its wait, its exact retry, and its return to the editor. */
  submit(
    send: PendingSend, write: Transmit, recover: AdmissionWait['recover'], message: SentMessage,
  ): boolean {
    if (!this.begin(send)) return false;
    const admission: AdmissionWait = {
      send: () => write(admission.transmission = randomUUID()), recover, message,
    };
    this.admission = admission;
    if (!admission.send()) this.reject('unconfirmed');
    return true;
  }

  /** What an error frame says about the message awaiting its acknowledgement. */
  answer(frame: WsEnvelope): SendAnswer | null {
    if (!this.admission) return null;
    const { transmission, message } = this.admission;
    return sendAnswer(frame, this.pending, transmission, message.resent || message.attempts > 1);
  }

  get unanswered(): SentMessage | undefined { return this.admission?.message; }

  get repeatedOnReconnect(): boolean { return !!this.admission?.repeatedOnReconnect; }

  /** Stop also withdraws consent to repeat a still-unconfirmed send.
   * This applies even if the current Worker cannot cancel by request. */
  stopAdmission(): void {
    if (!this.admission) return;
    this.admission.stopRequested = true;
    if (this.admission.retry) clearTimeout(this.admission.retry);
  }

  /** Called only on a fresh capability announcement from the local Worker. */
  repeatLostSend(): void {
    const admission = this.admission;
    if (!admission) return;
    const { message } = admission;
    if (!message.lost || admission.stopRequested || this.stop.commandId
      || message.attempts >= SEND_ATTEMPTS) return;
    if (!admission.send()) return;
    admission.repeatedOnReconnect = true;
    message.lost = false;
    message.attempts += 1;
    message.waitingSince = Date.now();
  }

  /** Whether the send has waited long enough. `alive` says that its
   * connection was heard lately: a computer that slept through the wait
   * must first find out whether the connection still exists. A repeat that
   * `request_pending` asks for does not extend the wait. */
  overdue(alive: boolean): boolean {
    const message = this.unanswered;
    return !!message && (alive || message.lost) && Date.now() - message.waitingSince >= UNANSWERED_LIMIT_MS;
  }

  get awaitingLocalReply(): boolean {
    return !!this.owner?.requestId && !this.waitingForView;
  }

  requestSnapshot(onTimeout: () => void): string | undefined {
    if (!this.owner?.executionId || this.probe) return;
    const id = randomUUID();
    const timer = setTimeout(() => {
      if (this.takeSnapshot(id)) onTimeout();
    }, CONTROL_TIMEOUT_MS);
    timer.unref?.();
    this.probe = { id, timer };
    return id;
  }

  takeSnapshot(requestId?: string): boolean {
    if (!requestId || this.probe?.id !== requestId) return false;
    this.clearProbe();
    return true;
  }

  private clearProbe(): void {
    if (this.probe) clearTimeout(this.probe.timer);
    this.probe = undefined;
  }

  private clearAdmission(): void {
    if (!this.admission) return;
    if (this.admission.retry) clearTimeout(this.admission.retry);
    this.admission = undefined;
    this.onAnswered();
  }

  retryPending(wait: unknown): void {
    const admission = this.admission;
    if (!admission || admission.retry || admission.message.lost || admission.stopRequested
      || this.stop.commandId || admission.message.attempts >= SEND_ATTEMPTS) return;
    const delay = typeof wait === 'number' && Number.isFinite(wait) ? Math.max(wait, 100) : 1000;
    if (delay >= UNANSWERED_LIMIT_MS) return;
    admission.retry = setTimeout(() => {
      if (this.admission !== admission || admission.stopRequested || this.stop.commandId) return;
      if (!admission.send()) this.reject('unconfirmed');
      else admission.message.attempts += 1;
    }, delay);
    admission.retry.unref?.();
  }

  reject(issue: DeliveryIssue, reason?: string): void {
    const admission = this.admission;
    if (!admission) return;
    this.finish();
    if (reason) admission.recover(issue, reason);
    else admission.recover(issue);
  }

  private runSequence = 0;
  private readonly ended = new Set<string>();
  stop: StopState = { commandId: null };

  get busy(): boolean { return this.owner !== undefined; }
  get executionId(): string | undefined { return this.owner?.executionId; }
  get hydrated(): boolean { return !!this.owner?.hydrated; }
  get messageId(): string | undefined { return this.owner?.messageId; }
  get replyId(): string | undefined { return this.owner?.replyId; }
  get version(): number | undefined { return this.owner?.version; }
  get pending(): PendingSend | null {
    const turn = this.owner;
    return turn?.requestId && !turn.executionId
      ? { sessionId: turn.sessionId, requestId: turn.requestId } : null;
  }

  begin(send: PendingSend): boolean {
    if (this.owner) return false;
    this.owner = { ...send };
    this.stop = { commandId: null };
    return true;
  }

  matchesRequest(data: TurnFrame): boolean {
    const turn = this.owner;
    return !!turn?.requestId && data.session_id === turn.sessionId && data.client_request_id === turn.requestId;
  }

  acknowledge(data: TurnFrame): boolean {
    if (!this.matchesRequest(data) || !data.execution_id || !data.msg_id
      || this.ended.has(data.execution_id)) return false;
    // A run broadcast can have named the execution before the chat ACK.
    if (!this.pending) {
      if (!this.matches(data)) return false;
      if (!this.observe(data)) return false;
      this.owner!.replyId ??= data.reply_id;
      this.owner!.recoverIfUnsaved = undefined;
      return true;
    }
    this.clearAdmission();
    this.owner = {
      ...this.owner!, messageId: data.msg_id, replyId: data.reply_id,
      executionId: data.execution_id, version: data.status_version,
    };
    return true;
  }

  /** A receipt can precede or follow the ordinary ACK. Its envelope
   * message ID never identifies the original turn. */
  receipt(data: TurnFrame): boolean {
    if (!this.matchesRequest(data) || !data.execution_id || !data.msg_id) return false;
    if (this.pending) {
      const recover = this.admission?.recover;
      if (!this.acknowledge(data)) return false;
      this.owner!.recoverIfUnsaved = recover;
      return true;
    }
    if (this.owner?.messageId !== data.msg_id) return false;
    return this.observe(data);
  }

  /** A failed execution may have been admitted but never written either
   * message. Its receipt names the original user row, not the envelope. */
  notSaved(data: TurnFrame & { original_msg_id?: unknown; status?: unknown }, reason: string): boolean {
    if (!this.matchesRequest(data)) return false;
    if (this.pending) {
      this.reject('refused', reason);
      return true;
    }
    const recover = this.owner?.recoverIfUnsaved;
    if (!recover || typeof data.original_msg_id !== 'string' || data.original_msg_id !== this.messageId
      || !terminalStatus(data.status) || !Number.isSafeInteger(data.status_version)
      || !this.observe({ ...data, msg_id: data.original_msg_id })) return false;
    this.finish();
    recover('refused', reason);
    return true;
  }

  private matches(data: TurnFrame): boolean {
    const turn = this.owner;
    if (!turn || (data.session_id && data.session_id !== turn.sessionId)) return false;
    if (turn.requestId && data.client_request_id && data.client_request_id !== turn.requestId) return false;
    if (turn.replyId && ((data.assistant_msg_id && data.assistant_msg_id !== turn.replyId)
      || (data.reply_id && data.reply_id !== turn.replyId))) return false;
    if (data.msg_id && turn.messageId && data.msg_id !== turn.messageId) return false;
    if (data.execution_id && turn.executionId) return data.execution_id === turn.executionId;
    return (!!data.msg_id && data.msg_id === turn.messageId) || this.matchesRequest(data);
  }

  acceptsResponse(data: TurnFrame): boolean {
    if (!this.owner) return !data.execution_id || !this.ended.has(data.execution_id);
    if (this.pending) return this.matchesRequest(data);
    if (data.execution_id || data.msg_id || data.client_request_id) return this.matches(data);
    return false;
  }

  // Only the exact execution can advance its version or signal its end.
  observe(data: TurnFrame): boolean {
    if (!data.execution_id || data.execution_id !== this.executionId || !this.matches(data)) return false;
    if (typeof data.status_version === 'number') {
      if (data.status_version < (this.version ?? 0)) return false;
      this.owner!.version = data.status_version;
    }
    return true;
  }

  ordered(sequence: number | undefined): boolean {
    if (typeof sequence !== 'number') return true;
    if (sequence < this.runSequence) return false;
    this.runSequence = sequence;
    return true;
  }

  /** A Worker may resume an interrupted turn after an initial idle read.
   * Only the follow-up read prompted by its restart decision may reopen it. */
  restore(data: TurnFrame, resume: boolean): boolean {
    if (!data.execution_id || !data.session_id || this.pending || !this.ordered(data.run_seq)) return false;
    if (resume) this.ended.delete(data.execution_id);
    if (!this.running(data)) return false;
    this.owner!.hydrated = true;
    return true;
  }

  running(data: TurnFrame): boolean {
    if (!data.session_id || !data.execution_id || !this.ordered(data.run_seq)
      || this.ended.has(data.execution_id)) return false;
    if (this.pending) return this.acknowledge(data);
    if (this.executionId === data.execution_id) return this.observe(data);
    // A broadcast without a request ID can precede the matching ACK.
    // A different execution does not take over an active local submission.
    if (this.owner?.requestId) return false;
    this.owner = {
      sessionId: data.session_id, messageId: data.msg_id, replyId: data.reply_id,
      executionId: data.execution_id, version: data.status_version,
    };
    this.stop = { commandId: null };
    return true;
  }

  /** Whether a run frame names a later turn of the branch than the one shown, whose end may still be on its
   * way: the Worker starts a waiting message as soon as the branch is free. */
  isSucceeded(data: TurnFrame): boolean {
    return !!data.execution_id && !!this.executionId && data.execution_id !== this.executionId
      && !this.ended.has(data.execution_id) && typeof data.run_seq === 'number' && this.ordered(data.run_seq);
  }

  clears(data: TurnFrame): boolean {
    return this.ordered(data.run_seq) && !!this.owner && !this.pending && this.matches(data);
  }

  finish(): void {
    this.clearProbe();
    this.clearAdmission();
    const id = this.executionId;
    if (id) {
      this.ended.add(id);
      if (this.ended.size > 64) this.ended.delete(this.ended.values().next().value!);
    }
    this.owner = undefined;
    this.stop = { commandId: null };
  }

  // Switching branches detaches from a live execution without ending it.
  detach(): void {
    this.clearProbe();
    this.clearControls();
    this.clearAdmission();
    this.viewed();
    this.owner = undefined;
    this.stop = { commandId: null };
    this.runSequence = 0;
  }

  disconnected(session?: string): void {
    this.clearControls();
    this.runSequence = 0;
    this.clearProbe();
    if (session) this.waitForView();
    const pending = this.pending;
    if (pending?.sessionId.startsWith('local_')) this.lostDraft = pending.sessionId;
    const admission = this.admission;
    if (admission && !admission.stopRequested && !this.stop.commandId) {
      if (admission.retry) clearTimeout(admission.retry);
      admission.retry = undefined;
      // Later connections that close too do not start the wait again.
      if (!admission.message.lost) admission.message.waitingSince = Date.now();
      admission.message.lost = true;
    } else {
      this.reject('unconfirmed');
    }
  }
}
