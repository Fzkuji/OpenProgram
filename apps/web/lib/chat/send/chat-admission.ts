/** One short-lived acknowledgement wait per conversation. Only an explicit
 * request_pending permits repeating the same command on the same connection.
 * The frame never goes into a diagnostic log or browser storage. */
interface AdmissionTarget {
  id: string;
  executionId?: string;
  messageId?: string;
  version?: number;
}

interface Admission extends AdmissionTarget {
  // An execution can report progress before the ACK names it.
  unboundVersions?: Map<string, number>;
  /** The `request_id` of the last write. Every write has its own, so a late
   *  answer to one before it cannot end the wait for this one. */
  transport: string;
  /** The message was written before, without a definite answer. */
  repeated: boolean;
  /** Writes the message again and returns that write's `request_id`. */
  repeat?: () => string | undefined;
  deadline: ReturnType<typeof setTimeout>;
  retry?: ReturnType<typeof setTimeout>;
}

const admissions = new Map<string, Admission>();
let onFinished: ((sid: string) => void) | undefined;

/** Called when a conversation no longer waits for a send's answer. */
export function whenAdmissionFinished(listener: (sid: string) => void): void {
  onFinished = listener;
}
const ACK_DEADLINE_MS = 20_000;
const MAX_UNBOUND_EXECUTIONS = 16;

// A repeated send's receipt can arrive after both ACK and task clearing.
// Keep identifiers only, one per session on this socket. An active ACK wait
// never competes with completed waits for space.
const confirmed = new Map<string, AdmissionTarget>();
const MAX_CONFIRMED = 128;

interface AdmissionFrame {
  client_request_id?: string;
  execution_id?: string;
  msg_id?: string;
  status_version?: number;
}

/** Bind only by request ID, then follow an execution even if a clear or
 * Stop has retired its visible task. An older ACK can acknowledge delivery
 * but cannot lower the version required of a terminal receipt. */
export function observeAdmission(
  sid: string,
  frame: AdmissionFrame,
  source: "run" | "ack" | "receipt" = "run",
): boolean {
  const waiting = admissions.get(sid);
  const target = waiting ?? confirmed.get(sid);
  if (!target || !frame.execution_id) return false;
  if (source !== "run" && (!frame.msg_id || !frame.client_request_id)) return false;
  if (frame.client_request_id && frame.client_request_id !== target.id) return false;
  if (target.executionId && frame.execution_id !== target.executionId) return false;
  if (target.messageId && frame.msg_id && frame.msg_id !== target.messageId) return false;

  const version = typeof frame.status_version === "number" && Number.isSafeInteger(frame.status_version)
    && frame.status_version >= 0 ? frame.status_version : undefined;
  if (!target.executionId && frame.client_request_id !== target.id) {
    // A session may have other executions. Record only the version, never
    // assign this execution to the send until a frame identifies the request.
    if (waiting && source === "run" && version !== undefined) {
      const seen = waiting.unboundVersions ??= new Map<string, number>();
      seen.set(frame.execution_id, Math.max(seen.get(frame.execution_id) ?? 0, version));
      if (seen.size > MAX_UNBOUND_EXECUTIONS) seen.delete(seen.keys().next().value!);
    }
    return false;
  }

  const known = Math.max(target.version ?? 0, waiting?.unboundVersions?.get(frame.execution_id) ?? 0);
  if (source === "receipt" && (version === undefined || version < known)) return false;
  target.executionId = frame.execution_id;
  target.messageId ??= frame.msg_id;
  target.version = Math.max(known, version ?? 0);
  if (waiting) delete waiting.unboundVersions;
  if (waiting && source !== "run") {
    // Copy the identity before ACK cleanup. Never retain the command or callbacks.
    const { id, executionId, messageId, version } = target;
    confirmed.set(sid, { id, executionId, messageId, version });
    if (confirmed.size > MAX_CONFIRMED) confirmed.delete(confirmed.keys().next().value!);
  }
  return true;
}

export function forgetConfirmedAdmission(sid: string, executionId: string): void {
  if (confirmed.get(sid)?.executionId === executionId) confirmed.delete(sid);
}

export function clearAdmissionObservations(): void {
  confirmed.clear();
  for (const waiting of admissions.values()) {
    delete waiting.unboundVersions;
    delete waiting.executionId;
    delete waiting.messageId;
    delete waiting.version;
  }
}

/** The running projection can identify the request before its ACK.
 * A late busy refusal cannot send that execution a second time. */
export function hasObservedExecution(sid: string, requestId: string): boolean {
  const record = admissions.get(sid);
  return record?.id === requestId && !!record.executionId;
}

export function awaitingAdmission(sid: string): boolean {
  return admissions.has(sid);
}

export function finishAdmission(sid: string): void {
  const record = admissions.get(sid);
  if (!record) return;
  admissions.delete(sid);
  clearTimeout(record.deadline);
  if (record.retry !== undefined) clearTimeout(record.retry);
  onFinished?.(sid);
}

export function currentTransmission(sid: string): { requestId: string; repeated: boolean } | undefined {
  const waiting = admissions.get(sid);
  return waiting && { requestId: waiting.transport, repeated: waiting.repeated };
}

export function watchAdmission(
  sid: string,
  id: string,
  transport: string,
  repeat: () => string | undefined,
  onTimeout: () => void,
  repeated = false,
): void {
  finishAdmission(sid);
  confirmed.delete(sid);
  const record: Admission = {
    id, transport, repeated, repeat,
    deadline: setTimeout(() => {
      if (admissions.get(sid) !== record) return;
      finishAdmission(sid);
      onTimeout();
    }, ACK_DEADLINE_MS),
  };
  admissions.set(sid, record);
}

export function admissionPending(sid: string, id: string, delay: unknown): void {
  const record = admissions.get(sid);
  if (!record || record.id !== id || !record.repeat || record.retry !== undefined) return;
  const wait = typeof delay === "number" && Number.isFinite(delay) ? Math.max(100, delay) : 1000;
  if (wait >= ACK_DEADLINE_MS) return;
  record.retry = setTimeout(() => {
    if (admissions.get(sid) !== record) return;
    const repeat = record.repeat;
    record.repeat = undefined;
    const transport = repeat?.();
    if (transport) Object.assign(record, { transport, repeated: true });
  }, wait);
}
