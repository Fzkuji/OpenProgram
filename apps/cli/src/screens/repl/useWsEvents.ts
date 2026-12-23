/**
 * useWsEvents — registers the WS message handler for REPL.
 *
 * Latest Ref Pattern: effect re-registers only on client change.
 * All ctx fields are read via ctxRef so the handler always sees
 * current state without needing exhaustive-deps.
 */
import { useEffect, useRef } from 'react';
import { REPLY_INTERRUPTED, closeTurn, isCutOff, joinReply, openTurn, replyIdOf } from './shownTurn.js';
import {
  FAILED_UNANSWERED, HOLD_ASK_MS, HOLD_LIMIT_MS, MAY_HAVE_ARRIVED, NOT_ANSWERED, NOT_RECEIVED,
  REPEAT_SEND, SEND_ATTEMPTS, UNANSWERED_NOTICE_MS, refused, runningActivity, waitingActivity, type QueueHold,
} from './sentMessage.js';
import { terminalStatus, type TurnLifecycle } from './turnLifecycle.js';
import { handleAdmission, handleCommandSnapshot, handleRunningTaskEnvelope } from './turnEvents.js';
import {
  BackendClient,
  ChatResponseData,
  WsEnvelope,
  StatsEnvelope,
  ConnectionState,
  JobResource,
  JobRow,
} from '../../ws/client.js';
import type { CommandUpdate, TurnError } from '../../ws/wire.generated.js';
import { Turn, type TurnBlock } from '../../components/Turn.js';
import { trimHistoryFile } from '../../utils/history.js';
import { randomLocalId, renderModel, stripProviderPrefix } from './helpers.js';
import { forgetCompaction, handleChatResponse, offSelectedBranch, selectBranch } from './wsHandlers/handleChatResponse.js';
import { isControlError } from '../../commands/controlRequests.js';
import { attachTodoBoard, changedTask } from './wsHandlers/streamingHelpers.js';
import { handleChannelTurn } from './wsHandlers/handleChannelTurn.js';
import { applyListFrame, type ConversationList } from './conversationList.js';
import { decisionFromFrame, enqueueDecision } from './questionDecision.js';
import type { SettingRow } from '../../components/SettingsPanel.js';
import type {
  Activity,
  AgentInfo,
  ChannelAccountRow,
  ChannelActivity,
  PendingAttach,
  PendingDecision,
  PermissionMode,
  PickerKind,
  SearchResultRow,
  SessionAliasRow,
  ThinkingEffort,
} from './types.js';
import { formatJobResourceMessage } from '../../commands/jobResource.js';

export interface LoadedBlock {
  type?: string;
  text?: string;
  tool?: string;
  tool_call_id?: string;
  input?: unknown;
  result?: string | null;
  is_error?: boolean;
  outcome?: string | null;
  full_output?: { total_lines?: number | null } | null;
}

export interface LoadedMessage {
  id?: string;
  role?: string;
  content?: string;
  thinking?: string | null;
  blocks?: LoadedBlock[];
}

function serializeLoadedInput(input: unknown): string | undefined {
  if (typeof input === 'string') return input || undefined;
  if (input && typeof input === 'object') {
    try {
      return JSON.stringify(input);
    } catch {
      return undefined;
    }
  }
  return undefined;
}

const loadedTurnId = (sessionId: string | undefined, index: number): string =>
  `loaded-${sessionId ?? 's'}-${index}`;

/** Hydrate `session_loaded.messages` including thinking & tool blocks when present. */
export function hydrateLoadedMessages(
  sessionId: string | undefined,
  messages: LoadedMessage[] | undefined,
): Turn[] {
  const turns: Turn[] = [];
  (messages ?? []).forEach((m, i) => {
    if (!m.role) return;
    const role = (
      m.role === 'assistant' ? 'assistant' : m.role === 'user' ? 'user' : 'system'
    ) as 'assistant' | 'user' | 'system';
    const turnId = loadedTurnId(sessionId, i);
    const blocks: TurnBlock[] = [];

    if (Array.isArray(m.blocks) && m.blocks.length > 0) {
      m.blocks.forEach((b, idx) => {
        if (b.type === 'thinking' && typeof b.text === 'string' && b.text) {
          blocks.push({ kind: 'thinking', text: b.text });
        } else if (b.type === 'text' && typeof b.text === 'string' && b.text) {
          blocks.push({ kind: 'text', text: b.text });
        } else if (b.type === 'tool' && typeof b.tool === 'string' && b.tool) {
          const isErr =
            Boolean(b.is_error) || b.outcome === 'unknown' || b.outcome === 'not_started';
          const totalLines = b.full_output?.total_lines;
          blocks.push({
            kind: 'tool',
            call: {
              id: `${turnId}-t${idx}`,
              ...(b.tool_call_id ? { callId: b.tool_call_id } : {}),
              tool: b.tool,
              input: serializeLoadedInput(b.input),
              result: typeof b.result === 'string' ? b.result : undefined,
              status: isErr ? 'error' : 'done',
              ...(typeof totalLines === 'number' ? { totalLines } : {}),
            },
          });
        }
      });
    } else if (role === 'assistant' && typeof m.thinking === 'string' && m.thinking) {
      blocks.push({ kind: 'thinking', text: m.thinking });
      if (m.content) blocks.push({ kind: 'text', text: m.content });
    }

    if (!m.content && blocks.length === 0) return;
    turns.push({
      id: turnId,
      role,
      text: m.content ?? '',
      ...(blocks.length > 0 ? { blocks } : {}),
    });
  });
  return turns;
}

export interface WsEventsCtx {
  client: BackendClient;

  // helpers reused by callers outside the WS handler
  pushSystem: (text: string) => void;
  finishTurn: () => void;

  // state read inside dispatch (always latest via ref pattern)
  bellEnabled: boolean;
  conversationId: string | undefined;
  chosenChannel: string | undefined;
  chosenAccount: string | undefined;

  // setters
  setConversationId: React.Dispatch<React.SetStateAction<string | undefined>>;
  setStreaming: React.Dispatch<React.SetStateAction<Turn | null>>;
  setActivity: React.Dispatch<React.SetStateAction<Activity | null>>;
  setCommitted: React.Dispatch<React.SetStateAction<Turn[]>>;
  setTokensByConv: React.Dispatch<React.SetStateAction<Record<string, { input?: number; output?: number }>>>;
  setWindowByConv: React.Dispatch<React.SetStateAction<Record<string, number>>>;
  setTokenStatsByConv: React.Dispatch<React.SetStateAction<Record<string, {
    current_tokens: number;
    context_window: number;
    cache_hit_rate: number;
    cache_read_total: number;
    source_mix: Record<string, number>;
  }>>>;
  setStats: React.Dispatch<React.SetStateAction<StatsEnvelope['data'] | undefined>>;
  setModel: React.Dispatch<React.SetStateAction<string | undefined>>;
  setAgent: React.Dispatch<React.SetStateAction<string | undefined>>;
  setAgentsList: React.Dispatch<React.SetStateAction<AgentInfo[]>>;
  setModelsList: React.Dispatch<React.SetStateAction<string[]>>;
  setSettingsRows: React.Dispatch<React.SetStateAction<SettingRow[]>>;
  setJobsList: React.Dispatch<React.SetStateAction<JobRow[]>>;
  setSelectedJob: React.Dispatch<React.SetStateAction<JobRow | null>>;
  setChannelAccounts: React.Dispatch<React.SetStateAction<ChannelAccountRow[]>>;
  /** The /resume list is open: its frames are taken in only then, and opening it asks for all of it. */
  listOpen: boolean;
  setConversations: React.Dispatch<React.SetStateAction<ConversationList>>;
  setQrAscii: React.Dispatch<React.SetStateAction<string | undefined>>;
  setQrStatus: React.Dispatch<React.SetStateAction<string | undefined>>;
  setPickerKind: React.Dispatch<React.SetStateAction<PickerKind>>;
  setPendingDecisions: React.Dispatch<React.SetStateAction<PendingDecision[]>>;
  setChosenChannel: React.Dispatch<React.SetStateAction<string | undefined>>;
  setChosenAccount: React.Dispatch<React.SetStateAction<string | undefined>>;
  setConversationTitle: React.Dispatch<React.SetStateAction<string | undefined>>;
  setConnState: React.Dispatch<React.SetStateAction<ConnectionState>>;
  setThinkingEffort: React.Dispatch<React.SetStateAction<ThinkingEffort>>;
  restorePermission: (data: Extract<WsEnvelope, { type: 'session_loaded' }>['data']) => void;
  setSearchResults: React.Dispatch<React.SetStateAction<SearchResultRow[]>>;
  setContextSearchQuery: React.Dispatch<React.SetStateAction<string>>;
  setSessionLiveByConv: React.Dispatch<React.SetStateAction<Record<string, boolean>>>;
  /**
   * Per-conv ambient activity for any conv the TUI is NOT currently
   * focused on. Wechat / telegram inbound turns push into this map so
   * the user sees live "📱 wechat:bot42 → main: streaming…" updates in
   * the bottom feed even while staring at a different session.
   */
  setChannelActivityByConv: React.Dispatch<React.SetStateAction<Record<string, ChannelActivity>>>;

  // refs (object identity stable, no need for ref pattern)
  agentSetRef: React.MutableRefObject<boolean>;
  sessionAliasesPrintRef: React.MutableRefObject<boolean>;
  sessionAliasesRef: React.MutableRefObject<SessionAliasRow[]>;
  turn: TurnLifecycle;
  streamingRef: React.MutableRefObject<Turn | null>;
  isElsewhere: (sessionId: string) => boolean;
  isDraft: (sessionId: string) => boolean;
  stored: (sessionId: string) => void;
  holdRef: React.MutableRefObject<QueueHold | null>;
  setHold: (hold: QueueHold | null) => void;
  identifyAdmittedBranch: (sid: string, branch?: string) => void;
  selectQueueBranch: (sid: string, branch: unknown, source: 'read' | 'checkout') => void;
}

/** The `session_loaded` frame's data as the REPL reads it. */
interface LoadedSession {
  id?: string;
  request_id?: string | null;
  run_seq?: number;
  run_active?: boolean;
  /** A restarted Worker has not decided whether an interrupted turn goes on. */
  restart_undecided?: boolean;
  title?: string;
  messages?: LoadedMessage[];
  provider_info?: { model?: string };
  settings?: {
    thinking_effort?: ThinkingEffort | null;
    permission_mode?: PermissionMode | null;
  };
  active_branch_id?: string | null;
  run_task?: { op_id?: string; op_kind?: string; reply_id?: string | null; msg_id?: string; execution_id?: string; status_version?: number } | null;
}

interface RunCheck {
  sessionId: string;
  requestId: string;
  mode: 'open' | 'recover' | 'refresh';
  retries: number;
  resume?: string;
  notice?: string;
}

/** How long to wait before a failed read of the conversation is repeated. */
const LOAD_RETRY_MS = 1000;

/** A turn that ended because a reply named no running one. */
interface EndedTurn {
  sessionId: string;
  executionId: string | undefined;
  marked: boolean;
}

/** The place of the row `replyId` among the hydrated `turns`, or -1. */
function replyAt(turns: Turn[], data: LoadedSession, replyId: string | undefined): number {
  const index = replyId ? (data.messages ?? []).findIndex((m) => m.id === replyId) : -1;
  return index < 0 ? -1 : turns.findIndex((turn) => turn.id === loadedTurnId(data.id, index));
}

const interruptedLine = (): Turn => ({ id: `i-${Date.now()}`, role: 'system', text: REPLY_INTERRUPTED });

type JobEnvelopeCtx = Pick<
  WsEventsCtx,
  'setJobsList' | 'setSelectedJob' | 'setPickerKind' | 'pushSystem'
>;

export function handleJobEnvelope(ev: WsEnvelope, ctx: JobEnvelopeCtx): boolean {
  if (ev.type === 'jobs_list') {
    ctx.setJobsList(ev.data.jobs ?? []);
    ctx.pushSystem(formatJobResourceMessage('jobs_list', ev.data));
    return true;
  }
  if (ev.type === 'job') {
    ctx.setSelectedJob(ev.data.job);
    if (ev.data.job) ctx.setPickerKind('job_detail');
    ctx.pushSystem(formatJobResourceMessage('job', ev.data));
    return true;
  }
  if (ev.type !== 'job_status' && ev.type !== 'execution.command.updated') return false;

  if (ev.type === 'execution.command.updated') {
    const { execution, command, event_cursor }: Partial<CommandUpdate> = ev.data ?? ev;
    const executionId = String(
      execution?.execution_id ?? command?.execution_id ?? '',
    );
    if (!executionId) return true;
    ctx.setJobsList((rows) => rows.map((job) => (
      (job.execution_id ?? job.id) === executionId
        ? {
            ...job,
            execution_id: executionId,
            status: String(execution?.status ?? job.status),
            status_version: typeof execution?.status_version === 'number'
              ? execution.status_version : job.status_version,
            event_cursor,
            resource: {
              ...(job.resource || {}),
              execution_id: executionId,
              status: String(execution?.status ?? job.status),
              status_version: typeof execution?.status_version === 'number'
                ? execution.status_version : job.status_version,
              event_cursor,
              execution,
              resource: execution?.resource as JobResource | null | undefined,
              job_id: job.resource?.job_id ?? job.id,
            },
          }
        : job
    )));
    ctx.setSelectedJob((job) => (
      job && (job.execution_id ?? job.id) === executionId
        ? {
            ...job,
            status: String(execution?.status ?? job.status),
            status_version: typeof execution?.status_version === 'number'
              ? execution.status_version : job.status_version,
          }
        : job
    ));
    return true;
  }

  const patch: Partial<JobRow> = {
    status: ev.data.status ?? 'unknown',
    ...(ev.data.resource ? { resource: ev.data.resource } : {}),
  };
  ctx.setJobsList((rows) => rows.map((job) => (
    job.id === ev.data.job_id ? { ...job, ...patch } : job
  )));
  ctx.setSelectedJob((job) => (
    job?.id === ev.data.job_id ? { ...job, ...patch } : job
  ));
  return true;
}

type OperationErrorEnvelopeCtx = Pick<WsEventsCtx, 'conversationId' | 'setCommitted'>;

/** An error about a `chat` command. It ends a message or a control command
 *  only through its identifiers, never by its conversation. */
const isChatError = (ev: WsEnvelope): boolean => (
  ev.type === 'error' ? ev.action === 'chat'
    : (ev.type === 'operation_error' || ev.type === 'action_error') && ev.data?.action === 'chat'
);

function safeOperationMetadata(value: unknown): string | undefined {
  if (typeof value !== 'string' || !value || [...value].length > 128) return undefined;
  return [...value].some((char) => char !== ' ' && /[\p{C}\p{Z}]/u.test(char))
    ? undefined
    : value;
}

export function handleOperationErrorEnvelope(
  ev: WsEnvelope,
  ctx: OperationErrorEnvelopeCtx,
): boolean {
  if (ev.type !== 'operation_error' && ev.type !== 'action_error') return false;
  const sessionId = safeOperationMetadata(ev.data?.session_id);
  if (sessionId && sessionId !== ctx.conversationId) return true;
  const action = safeOperationMetadata(ev.data?.action) ?? '?';
  const unknownAction = ev.data?.code === 'unknown_action'
    || (ev.type === 'action_error' && !ev.data?.code);
  const text = action === 'load_session' && ev.data?.code === 'session_not_found'
    ? 'This conversation no longer exists.'
    : unknownAction
    ? `error: unknown action ${action}`
    : `error: action ${action} failed`;
  ctx.setCommitted((turns) => [
    ...turns,
    { id: `e-${Date.now()}`, role: 'system', text },
  ]);
  return true;
}

export { handleRunningTaskEnvelope };

export function useWsEvents(ctx: WsEventsCtx) {
  const ctxRef = useRef(ctx);
  ctxRef.current = ctx;
  const reads = useRef({ reload: () => {}, retire: () => {}, cancelRefresh: () => {} });

  useEffect(() => {
    const { client } = ctxRef.current;

    let check: RunCheck | undefined;
    let loadRetry: ReturnType<typeof setTimeout> | undefined;
    let ended: EndedTurn | undefined;
    let cutOff: string | undefined;
    let operationId: string | undefined;
    // A restart decision can arrive before the older read it supersedes.
    let decidedSeq = 0;

    const hold = (c: WsEventsCtx, sessionId: string, waitsFor: QueueHold['waitsFor']) => {
      c.setHold({ sessionId, waitsFor, until: Date.now() + HOLD_LIMIT_MS });
    };

    const retire = () => {
      clearTimeout(loadRetry);
      check = undefined;
    };
    const checkRun = (
      c: WsEventsCtx, sessionId: string, notice?: string,
      mode: RunCheck['mode'] = 'recover', retries = 0,
    ) => {
      if (c.turn.checkingOut || sessionId !== c.conversationId) return;
      if (mode === 'refresh' && (c.turn.waitingForView || c.holdRef.current)) mode = 'recover';
      retire();
      const requestId = randomLocalId();
      check = { sessionId, requestId, notice, mode, retries,
        resume: ended?.sessionId === sessionId ? ended.executionId : undefined };
      // An initial view has no branch yet. Explicit checkout is still
      // allowed, but no queued message can run before this read returns.
      // A confirmed terminal receipt needs only a transcript refresh.
      if (mode === 'recover') c.turn.waitForView();
      if (mode !== 'refresh') hold(c, sessionId, 'load');
      else {
        loadRetry = setTimeout(retire, HOLD_LIMIT_MS);
        loadRetry.unref?.();
      }
      client.send({ action: 'load_session', session_id: sessionId, request_id: requestId });
    };

    reads.current.retire = () => {
      retire();
      decidedSeq = 0;
      ended = undefined;
      cutOff = undefined;
      operationId = undefined;
    };
    reads.current.reload = () => {
      const c = ctxRef.current;
      if (c.conversationId && client.getState() === 'connected') checkRun(c, c.conversationId);
    };
    reads.current.cancelRefresh = () => {
      if (check?.mode === 'refresh') retire();
    };

    const releaseCheck = (c: WsEventsCtx) => {
      retire();
      c.turn.viewed();
      c.setHold(null);
    };

    /** No wait lasts without an end: a held queue asks again, and a message
     *  without an answer comes back. */
    const poll = setInterval(() => {
      const c = ctxRef.current;
      const connected = client.getState() === 'connected';
      const held = c.holdRef?.current;
      if (held && held.sessionId === c.conversationId && connected && !c.turn.checkingOut) {
        if (Date.now() >= held.until) {
          // An unanswered read does not establish an idle branch. Ask for a
          // fresh view instead of sending queued messages into an unknown run.
          checkRun(c, held.sessionId, check?.notice, check?.mode);
        } else if (held.waitsFor === 'restart') {
          client.send({ action: 'get_run_state', session_id: held.sessionId });
        }
      }
      const message = c.turn?.unanswered;
      const sessionId = c.turn?.pending?.sessionId;
      if (!message || !sessionId) return;
      // A dead connection is replaced; what was sent on it is then lost.
      const alive = connected && client.checkConnection();
      if (c.turn.overdue(alive)) {
        const { lost } = message;
        c.turn.reject('unconfirmed', lost ? MAY_HAVE_ARRIVED : NOT_ANSWERED);
        // The Worker may have it all the same: show the turn if one runs.
        if (!lost) checkRun(c, sessionId, NOT_ANSWERED);
      } else if (connected && Date.now() - message.waitingSince >= UNANSWERED_NOTICE_MS) {
        c.setActivity(a => waitingActivity(a, message));
      }
    }, HOLD_ASK_MS);
    poll.unref?.();

    const retryRead = (asked: RunCheck) => {
      // Retire the failed attempt immediately. A delayed success may no
      // longer select its branch, even during the retry delay.
      clearTimeout(loadRetry);
      const waiting = { ...asked, requestId: '' };
      check = waiting;
      loadRetry = setTimeout(() => {
        const c = ctxRef.current;
        if (check === waiting && c.conversationId === asked.sessionId && client.getState() === 'connected') {
          checkRun(c, asked.sessionId, asked.notice, asked.mode, asked.retries + 1);
        }
      }, LOAD_RETRY_MS * 2 ** Math.min(asked.retries, 4));
      loadRetry.unref?.();
    };

    const checkFailed = (c: WsEventsCtx, ev: WsEnvelope): boolean => {
      const error = ev.type === 'operation_error' || ev.type === 'action_error' ? ev.data
        : ev.type === 'error' ? { ...ev, code: ev.error, retryable: true } : undefined;
      if (error?.action === 'get_run_state') {
        if (c.conversationId && error.session_id === c.conversationId
          && typeof error.request_id === 'string' && c.turn.takeSnapshot(error.request_id)) {
          checkRun(c, c.conversationId);
        }
        return true;
      }
      if (error?.action !== 'load_session') return false;
      const asked = check;
      if (!asked?.requestId || asked.sessionId !== error.session_id || asked.sessionId !== c.conversationId
        || error.request_id !== asked.requestId) return true;
      if (asked.mode === 'refresh') { retire(); return true; }
      if (error.retryable === true || error.code === 'handler_error') {
        retryRead(asked);
        return true;
      }
      const lost = c.turn.unanswered?.lost;
      const missing = error.code === 'session_not_found';
      if (lost) {
        c.turn.reject('unconfirmed', c.isDraft(asked.sessionId) ? (missing ? NOT_RECEIVED : MAY_HAVE_ARRIVED) : undefined);
      }
      if (missing && !c.turn.pending && (lost || c.turn.lostProvisional(asked.sessionId) || c.isDraft(asked.sessionId))) {
        releaseCheck(c);
        return true;
      }
      // A read that preceded a repeat cannot say whether it arrived.
      if (c.turn.pending) return true;
      // A permanent refusal needs a new selection or explicit reload.
      // No timeout is allowed to send drafts to a missing conversation.
      retire();
      c.turn.waitForView();
      c.setHold(null);
      return false;
    };

    /** A broadcast can request a fresh read, never clear a newer local turn.
     * A solicited snapshot is consumed by TurnLifecycle instead. */
    const restartDecision = (c: WsEventsCtx, d: Extract<WsEnvelope, { type: 'run_state' }>['data']) => {
      if (d.session_id !== c.conversationId || offSelectedBranch(d.branch_id, c.conversationId) || c.turn.pending) return;
      if (!check && !c.holdRef.current && !c.turn.hydrated && !ended) return;
      if (!d.restart_undecided) decidedSeq = Math.max(decidedSeq, d.run_seq ?? 0);
      if (check || !c.turn.ordered(d.run_seq)) return;
      const held = c.holdRef.current?.sessionId === d.session_id && c.holdRef.current.waitsFor === 'restart';
      if (c.turn.hydrated && d.run_task?.execution_id !== c.turn.executionId) {
        checkRun(c, d.session_id);
      } else if (held && d.restart_undecided) {
        hold(c, d.session_id, 'restart');
      } else if (!d.restart_undecided && !c.turn.busy && (held || (d.run_task && ended?.sessionId === d.session_id))) {
        checkRun(c, d.session_id);
      }
    };

    /** Merge text and tools only by the stored reply and execution ids. */
    const restoreTranscript = (c: WsEventsCtx, data: LoadedSession, asked?: RunCheck) => {
      const sessionId = data.id!;
      const rows = hydrateLoadedMessages(sessionId, data.messages);
      const { turn } = c;
      const shown = c.streamingRef.current;
      const previousId = turn.executionId;
      const previousReply = turn.replyId ?? replyIdOf(turn.messageId);
      const task = data.run_task;
      operationId = undefined;
      if (task?.execution_id) {
        const own = task.execution_id === previousId;
        if (previousId && !own) c.finishTurn();
        const replyId = task.reply_id ?? replyIdOf(task.msg_id);
        const restored = turn.restore({
          ...task, session_id: sessionId, run_seq: data.run_seq, reply_id: task.reply_id ?? undefined,
        }, asked?.resume === task.execution_id);
        if (!restored) return;
        if (shown && !own && replyAt(rows, data, previousReply) < 0) rows.push(closeTurn(shown), interruptedLine());
        const at = replyAt(rows, data, replyId);
        const stored = at < 0 ? undefined : rows.splice(at, 1)[0];
        const reply = stored ? joinReply(stored, own ? shown : null) : own ? shown : null;
        c.setStreaming(reply ? openTurn(reply, task.execution_id) : null);
        c.setActivity(runningActivity);
        ended = undefined;
      } else if (asked || data.run_active === false || task) {
        const at = replyAt(rows, data, previousReply);
        if (at >= 0) rows[at] = closeTurn(joinReply(rows[at]!, shown));
        else if (shown) rows.push(closeTurn(shown));
        const marked = (at < 0 && !!(shown || previousReply)) || (!!previousId && previousId === cutOff);
        if (marked) rows.push(interruptedLine());
        ended = previousId || shown ? { sessionId, executionId: previousId, marked } : undefined;
        forgetCompaction(sessionId);
        c.setStreaming(null);
        c.finishTurn();
        if (task || data.run_active === true) {
          // Rewind and compaction operations do not have an execution to stop.
          operationId = task?.op_id || task?.msg_id;
          hold(c, sessionId, 'load');
        }
      } else {
        c.setStreaming(null);
      }
      c.setCommitted(rows);
      if (asked?.notice) c.pushSystem(asked.notice);
    };

    const off = client.on((ev: WsEnvelope) => {
      const c = ctxRef.current;
      if (c.listOpen) c.setConversations((list) => applyListFrame(list, ev));
      const markSessionLive = (convId?: string) => {
        if (!convId) return;
        c.setSessionLiveByConv((m) => ({ ...m, [convId]: true }));
      };
      if (ev.type === 'execution.command.updated') handleCommandSnapshot(ev, c);
      // Session command errors are consumed by the original request listener.
      if (isControlError(ev)) return;
      if (handleJobEnvelope(ev, c) || checkFailed(c, ev)) {
        return;
      } else if (ev.type === 'worker_capabilities') {
        const sid = c.turn.pending?.sessionId;
        const message = c.turn.unanswered;
        if (!sid || !message?.lost || sid !== c.conversationId || c.isElsewhere(sid)
          || !client.hasCapability(REPEAT_SEND)) return;
        if (message.attempts >= SEND_ATTEMPTS || c.turn.stop.commandId) {
          c.turn.reject('unconfirmed', c.isDraft(sid) ? MAY_HAVE_ARRIVED : undefined);
        } else {
          c.turn.repeatLostSend();
        }
        return;
      } else if (ev.type === 'run_state' && !ev.data.request_id) {
        restartDecision(c, ev.data);
        return;
      } else if (ev.type === 'execution.replay') {
        const id = ev.data.execution_id;
        if (id && isCutOff(ev.data.snapshot?.status)) {
          cutOff = id;
          if (ended?.executionId === id && ended.sessionId === c.conversationId && !ended.marked) {
            ended.marked = true;
            c.setCommitted(rows => [...rows, interruptedLine()]);
          }
        }
        return;
      } else if (ev.type === 'running_task' && ev.data.session_id === c.conversationId
        && !offSelectedBranch(ev.data.branch_id, c.conversationId) && ended?.sessionId === ev.data.session_id
        && !c.turn.busy && !check) {
        checkRun(c, ev.data.session_id);
        return;
      } else if (ev.type === 'running_task_clear' && ev.data.session_id === c.conversationId
        && !offSelectedBranch(ev.data.branch_id, c.conversationId)
        && ((operationId && !c.turn.busy && operationId === ev.data.msg_id)
          || (c.turn.hydrated && c.turn.clears(ev.data) && c.streamingRef.current))) {
        checkRun(c, ev.data.session_id);
        return;
      } else if (isChatError(ev)) {
        if (c.turn.controlRefused(ev, c.pushSystem)) return;
        const sid = c.turn.pending?.sessionId;
        const answer = c.turn.answer(ev);
        if (!sid || !answer) return;
        if (answer.refused) {
          c.turn.reject('refused', `${answer.refused} It is back in the input.`);
        } else {
          // The turn may be running: the message waits with its request, and
          // the conversation is read to show what runs.
          c.turn.reject('unconfirmed');
          checkRun(c, sid);
        }
        return;
      } else if (ev.type === 'operation_error' || ev.type === 'action_error') {
        handleOperationErrorEnvelope(ev, c);
      } else if (handleRunningTaskEnvelope(ev, c, sid => checkRun(c, sid))) {
        return;
      } else if (ev.type === 'chat_ack') {
        // Named one by one, so that a field renamed in the wire definition breaks the typecheck.
        const { session_id, client_request_id, msg_id, reply_id, execution_id, status_version, branch_id } = ev.data;
        if (offSelectedBranch(branch_id, c.conversationId) || !c.turn.acknowledge({
          session_id, client_request_id, msg_id, reply_id, execution_id, status_version,
        })) return;
        if (check?.sessionId === session_id && c.turn.waitingForView) releaseCheck(c);
        c.stored(session_id);
        c.identifyAdmittedBranch(session_id, ev.data.admitted_branch_id);
        c.setActivity(runningActivity);
        c.setStreaming(s => s ? { ...s, executionId: execution_id } : s);
      } else if (ev.type === 'execution.updated') {
        const execution = ev.execution;
        if (execution && c.turn.observe(execution) && terminalStatus(execution.status)) {
          c.setStreaming(null);
          c.finishTurn();
        }
      } else if (ev.type === 'chat_response') {
        const data = ev.data;
        if ((data.type === 'local_command' || data.type === 'error') && c.turn.controlReply(
          data.client_request_id, offSelectedBranch(data.branch_id, c.conversationId) ? undefined : data.session_id,
          data.content, c.pushSystem,
        )) return;
        if (handleAdmission(data, c, (sid, notice, refresh) => {
          if (data.type === 'error' && data.code === 'request_admitted') c.stored(sid);
          checkRun(c, sid, notice, refresh ? 'refresh' : 'recover');
        })) return;
        const selected = !data.session_id || data.session_id === c.conversationId;
        const ownsTurn = ['result', 'error', 'local_command', 'status', 'stream_event'].includes(data.type);
        if (selected && ownsTurn && !c.turn.acceptsResponse(data)) return;
        if (selected && data.type === 'error' && c.turn.pending && !offSelectedBranch(data.branch_id, c.conversationId)) {
          const sid = c.turn.pending.sessionId;
          const detail = String(data.content || data.code || 'the Worker refused it.');
          // Another computer's turn that failed on its way back may have started.
          const elsewhere = Boolean((data as TurnError).machine_id);
          const reason = elsewhere ? `${FAILED_UNANSWERED} (${detail})` : refused(detail);
          if (data.code === 'branch_config_conflict') {
            // The selected branch may have changed elsewhere. Keep the
            // rejected message in its own queue until explicitly edited.
            c.turn.reject('refused');
            c.pushSystem(`Not sent: ${detail}`);
            return;
          }
          c.turn.reject(elsewhere ? 'unconfirmed' : 'refused', reason);
          if (data.code === 'run_active') checkRun(c, sid, reason);
          return;
        }
        handleChatResponse(data, c, markSessionLive);
        if (selected && !offSelectedBranch(data.branch_id, c.conversationId)) {
          if (data.type === 'result' && typeof data.content === 'string') c.finishTurn();
        }
      } else if (ev.type === 'stats') {
        c.setStats(ev.data);
        if (ev.data.agent?.model) c.setModel(ev.data.agent.model);
        if (ev.data.agent?.id && !c.agentSetRef.current) {
          c.agentSetRef.current = true;
          c.setAgent(ev.data.agent.id);
        }
      } else if (ev.type === 'models_list') {
        const list = ev.data?.models ?? [];
        c.setModelsList(list);
        if (ev.data?.current) c.setModel(ev.data.current);
      } else if (ev.type === 'settings') {
        c.setSettingsRows(((ev as { data?: SettingRow[] }).data) ?? []);
      } else if (ev.type === 'setting_result') {
        const d = (ev as {
          data: { key: string; applied?: string; value?: unknown; note?: string; error?: string };
        }).data;
        if (d.error) {
          c.pushSystem(`[settings] ${d.key}: ${d.error}`);
        } else {
          c.setSettingsRows((rows) =>
            rows.map((r) => (r.key === d.key ? { ...r, value: d.value } : r)));
          const when = d.applied === 'next_start' ? ' — takes effect next start' : '';
          c.pushSystem(`[settings] ${d.key} saved${when}${d.note ? ` (${d.note})` : ''}`);
        }
      } else if (ev.type === 'attended_changed') {
        // Three-surface sync: another surface (or this one) toggled whether
        // the agent may ask questions. Reflect it so the user sees the mode.
        const d = (ev as { data: { attended?: boolean } }).data;
        c.pushSystem(`[mode] ${d.attended ? 'attended — the agent may ask you questions'
          : 'unattended — questions are withheld'}`);
      } else if (ev.type === 'channel_accounts') {
        c.setChannelAccounts((ev.data ?? []) as ChannelAccountRow[]);
      } else if (ev.type === 'channel_account_added') {
        const data = (ev as { data: { ok?: boolean; channel?: string; account_id?: string; error?: string } }).data;
        if (data?.ok) {
          c.pushSystem(
            `Account added: ${data.channel}:${data.account_id}.\n` +
            `Next: /attach ${data.channel} ${data.account_id} <peer-id>\n` +
            `to bind a contact to the current session.`,
          );
          client.send({ action: 'list_channel_accounts' });
        } else {
          c.pushSystem(`Failed to add account: ${data?.error ?? 'unknown error'}`);
        }
      } else if (ev.type === 'spawn_job_result') {
        const d = ev.data as { job_id?: string; status?: string; error?: string };
        c.pushSystem(d.error
          ? `[job] spawn failed: ${d.error}`
          : `[job] spawned ${d.job_id ?? '?'} (${d.status ?? 'pending'})`);
      } else if (ev.type === 'qr_login') {
        // Server-driven QR-login state machine. Server pushes:
        //   qr_ready    → render the ASCII QR
        //   scanned     → user scanned, awaiting confirm tap
        //   confirmed   → Tencent acknowledged, creds received
        //   done        → credentials saved on disk; bind picker
        //   expired/error → close picker, surface error
        const data = ev.data ?? {};
        const phase = data.phase;
        if (phase === 'qr_ready') {
          c.setQrAscii(data.ascii ?? '(QR rendering not available — install qrcode)');
          c.setQrStatus(`Waiting for scan… (URL: ${data.url ?? ''})`);
        } else if (phase === 'scanned') {
          c.setQrStatus('Scanned. Tap "confirm" on your phone.');
        } else if (phase === 'confirmed') {
          c.setQrStatus('Confirmed. Saving credentials…');
        } else if (phase === 'done') {
          c.setQrAscii(undefined);
          c.setQrStatus(undefined);
          c.setChosenAccount(data.account_id);
          client.send({ action: 'list_channel_accounts' });
          // Login + bind = one logical step. Lazy-create a TUI
          // conversation if needed (server attach_session backs
          // it with an empty SessionDB row).
          const targetConvId = c.conversationId ?? `local_${randomLocalId()}`;
          if (!c.conversationId) {
            c.setConversationId(targetConvId);
          }
          client.send({
            action: 'attach_session',
            session_id: targetConvId,
            channel: data.channel ?? c.chosenChannel,
            account_id: data.account_id ?? c.chosenAccount,
            peer_kind: 'direct',
            peer_id: '*',
          } as never);
          c.pushSystem(
            `✅ Logged in to ${data.channel ?? '?'}:${data.account_id ?? '?'} ` +
            `and bound this conversation to receive every inbound message.\n` +
            `Switch later via /channel.`,
          );
          c.setPickerKind(null);
          c.setChosenChannel(undefined);
          c.setChosenAccount(undefined);
        } else if (phase === 'expired') {
          c.pushSystem('QR code expired. Try /channel again.');
          c.setQrAscii(undefined);
          c.setQrStatus(undefined);
          c.setPickerKind(null);
        } else if (phase === 'error') {
          c.pushSystem(`QR login failed: ${data.message ?? 'unknown error'}`);
          c.setQrAscii(undefined);
          c.setQrStatus(undefined);
          c.setPickerKind(null);
        }
      } else if (ev.type === 'search_results') {
        const data = ev.data ?? { query: '', results: [], total: 0 };
        const query = data.query ?? '';
        const results = (data.results ?? []) as SearchResultRow[];
        c.setContextSearchQuery(query);
        c.setSearchResults(results);
        if (!data.total) {
          c.pushSystem(`No matches for "${data.query}".`);
        } else {
          c.setPickerKind('context_search_results');
        }
      } else if (ev.type === 'channel_bindings') {
        const data = ev.data ?? [];
        const lines = data.length === 0
          ? ['(no channel bindings)']
          : data.map((b: { agent_id?: string; match?: { channel?: string; account_id?: string; peer?: string } }) =>
              `  ${b.match?.channel ?? '*'}:${b.match?.account_id ?? '*'}:${b.match?.peer ?? '*'} → ${b.agent_id ?? '?'}`,
            );
        c.pushSystem(`Channel bindings:\n${lines.join('\n')}`);
      } else if (ev.type === 'session_aliases') {
        const data = ev.data ?? [];
        // Cache the raw rows so the channel-binding picker can
        // show "you'll overwrite X" hints without re-fetching.
        c.sessionAliasesRef.current = data;
        if (c.sessionAliasesPrintRef.current) {
          c.sessionAliasesPrintRef.current = false;
          const lines = data.length === 0
            ? ['(no session aliases)']
            : data.map((a) => {
                const peerStr = a.peer
                  ? `${a.peer.kind ?? 'direct'}:${a.peer.id ?? '?'}`
                  : '?';
                return (
                  `  ${a.channel ?? '?'}:` +
                  `${a.account_id ?? '?'}:${peerStr} → ` +
                  `${a.agent_id ?? '?'}/${a.session_id ?? '?'}`
                );
              });
          c.pushSystem(`Session aliases:\n${lines.join('\n')}`);
        }
      } else if (ev.type === 'session_alias_changed') {
        const d = ev.data;
        // Server kicks one of these on every successful attach /
        // detach. The replaced field carries "you just overwrote
        // X" awareness — the whole point of the attach() refactor.
        if (d?.action === 'attached' && d.replaced) {
          const r = d.replaced;
          c.pushSystem(
            `⚠️  Replaced previous binding ` +
            `${r.channel ?? '?'}:${r.account_id ?? '?'}:` +
            `${r.peer?.id ?? '?'} → ${r.session_id ?? '?'}. ` +
            `Use /aliases to inspect.`,
          );
        }
        // Refresh the cache so subsequent picker descriptions
        // stay accurate. Server doesn't push the full list on
        // attach.
        client.send({ action: 'list_session_aliases' } as never);
      } else if (ev.type === 'session_loaded') {
        const data = ev.data as LoadedSession;
        if (!data.id || data.id !== c.conversationId || c.turn.checkingOut) return;
        const asked = check?.sessionId === data.id ? check : undefined;
        if (asked && (!asked.requestId || data.request_id !== asked.requestId)) return;
        if (!asked && (data.request_id || c.turn.waitingForView)) return;
        if (asked?.mode === 'refresh' && c.turn.busy) { retire(); return; }
        if (asked && typeof data.run_seq === 'number' && data.run_seq < decidedSeq) {
          checkRun(c, data.id, asked.notice, asked.mode);
          return;
        }
        if (data.active_branch_id !== null
          && (typeof data.active_branch_id !== 'string' || !data.active_branch_id.trim())) {
          if (asked?.mode === 'refresh') retire();
          else if (asked) retryRead(asked);
          return;
        }
        if (c.turn.pending) {
          // A read requested before a repeat cannot settle the send. When
          // no repeat was possible, return the original draft for editing.
          if (!asked || !c.turn.unanswered?.lost) return;
          const reason = c.isDraft(data.id) && !data.active_branch_id ? MAY_HAVE_ARRIVED : undefined;
          c.turn.reject('unconfirmed', reason);
          asked.notice = reason;
        }
        const changedBranch = offSelectedBranch(data.active_branch_id ?? undefined, data.id);
        if (!changedBranch && c.turn.awaitingLocalReply) return;
        if (!c.turn.ordered(data.run_seq)) {
          if (asked) checkRun(c, data.id, asked.notice, asked.mode);
          return;
        }
        if (changedBranch) {
          c.turn.detach();
          c.setStreaming(null);
          c.setActivity(null);
        }
        releaseCheck(c);
        c.stored(data.id);
        selectBranch(data.id, data.active_branch_id);
        c.selectQueueBranch(data.id, data.active_branch_id, 'read');
        c.restorePermission(ev.data);
        if (data.restart_undecided) hold(c, data.id, 'restart');
        if (data.title) c.setConversationTitle(data.title);
        if (data.id) {
          c.setSessionLiveByConv((m) => ({ ...m, [data.id!]: false }));
        }
        if (data.provider_info?.model) c.setModel(stripProviderPrefix(data.provider_info.model));
        const effort = data.settings?.thinking_effort;
        if (
          effort === 'off'
          || effort === 'minimal'
          || effort === 'low'
          || effort === 'medium'
          || effort === 'high'
          || effort === 'xhigh'
        ) {
          c.setThinkingEffort(effort);
        }

        restoreTranscript(c, data, asked);
      } else if (ev.type === 'model_switched') {
        if (ev.data?.model) c.setModel(ev.data.model);
        c.pushSystem(
          `Switched model → ${ev.data?.provider ?? '?'}:${ev.data?.model ?? '?'}`,
        );
      } else if (ev.type === 'agents_list') {
        const list = ev.data as AgentInfo[];
        c.setAgentsList(list);
        const def = list.find((a) => a.default) ?? list[0];
        if (def && !c.agentSetRef.current) {
          c.agentSetRef.current = true;
          c.setAgent(def.id);
          const m = renderModel(def.model);
          if (m) c.setModel(m);
          const effort = def.thinking_effort;
          if (
            effort === 'off'
            || effort === 'minimal'
            || effort === 'low'
            || effort === 'medium'
            || effort === 'high'
            || effort === 'xhigh'
          ) {
            c.setThinkingEffort(effort);
          }
        }
      } else if (ev.type === 'event') {
        const e = ev as { type: 'event'; event: string; data: Record<string, unknown> };
        if (e.event === 'agents') {
          client.send({ action: 'list_agents' });
          client.send({ action: 'stats' });
        }
      } else if (ev.type === 'channel_turn') {
        handleChannelTurn(ev.data, c, markSessionLive);
      } else if ((ev as { type: string }).type === 'todos_update') {
        // A task changed: the newest task call of the shown turn draws its steps.
        const d = (ev as unknown as { data?: { session_id?: string; branch_id?: string; changed?: unknown } }).data ?? {};
        if ((!d.session_id || d.session_id === c.conversationId) && !offSelectedBranch(d.branch_id, d.session_id ?? c.conversationId)) {
          const task = changedTask(d.changed);
          if (task) c.setStreaming((s) => (s ? { ...s, blocks: attachTodoBoard(s.blocks ?? [], task.board, task.title) } : s));
        }
      } else if (ev.type === 'question.asked') {
        // runtime.ask / confirm / approval — backend paused a function
        // and needs the user to decide. Enqueue (dedupe by id, so a
        // reconnect replay doesn't double-add) and surface the queue
        // head in the input slot as the `question` picker. Mirrors the
        // web composer's enqueueDecision (use-ws.ts).
        const decision = decisionFromFrame(ev.data);
        if (decision) {
          c.setPendingDecisions((arr) => enqueueDecision(arr, decision));
          c.setPickerKind('question');
        }
      } else if (ev.type === 'question.replied' || ev.type === 'question.rejected') {
        // Resolved here, answered elsewhere, or stopped — drop it from
        // the queue. If that empties the queue, release the input slot
        // back to PromptInput; otherwise the next decision surfaces.
        const id = ev.data?.id;
        if (id) {
          c.setPendingDecisions((arr) => {
            const next = arr.filter((p) => p.id !== id);
            c.setPickerKind((pk) =>
              pk === 'question' && next.length === 0 ? null : pk);
            return next;
          });
        }
      } else if (ev.type === 'error') {
        // Its request, if any, is answered by the code that sent it.
        if (ev.action === 'set_permission') return;
        const action = ev.error === 'forbidden' && !ev.data ? safeOperationMetadata(ev.action) : undefined;
        const msg = action ? `not authorized: ${action}` : ev.data?.message;
        if (!msg) return;
        c.setCommitted((m) => [...m, { id: `e-${Date.now()}`, role: 'system', text: `error: ${msg}` }]);
        // A connection-level error cannot settle a particular execution.
      }
    });
    const onConnection = (state: ConnectionState) => {
      const current = ctxRef.current;
      current.setConnState(state);
      if (state === 'disconnected' && current.turn) {
        reads.current.retire();
        current.turn.disconnected(current.conversationId);
      }
      if (state === 'connected' && current.conversationId) {
        checkRun(current, current.conversationId, undefined, current.turn.waitingForView ? 'recover' : 'open');
      }
    };
    const offState = client.onState(onConnection);
    client.send({ action: 'stats' });
    client.send({ action: 'list_agents' });
    // Boot-time prefetch of alias rows into sessionAliasesRef.
    // Silent (sessionAliasesPrintRef stays false) — purely so the
    // channel picker can render "you'll overwrite X" hints
    // without latency when /channel is opened later.
    client.send({ action: 'list_session_aliases' });
    trimHistoryFile();
    return () => {
      off();
      offState();
      retire();
      clearInterval(poll);
      ctxRef.current.turn?.detach();
    };
  }, [ctx.client]);

  // Selection changes are committed before a synchronous Worker reply can
  // be observed. A locally minted chat has no read to wait for.
  useEffect(() => {
    if (ctx.conversationId && ctx.turn.waitingForView && !ctx.holdRef.current) reads.current.reload();
  }, [ctx.conversationId, ctx.turn]);
  return reads.current;
}

// Re-export PendingAttach so REPL.tsx can import everything from
// useWsEvents without also importing types.ts a second time.
export type { PendingAttach };
