/**
 * useWsEvents — registers the WS message handler for REPL.
 *
 * Latest Ref Pattern: effect re-registers only on client change.
 * All ctx fields are read via ctxRef so the handler always sees
 * current state without needing exhaustive-deps.
 */
import { useEffect, useRef } from 'react';
import { REPLY_INTERRUPTED, isCutOff, replyIdOf } from './shownTurn.js';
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
  TranscriptPage,
} from '../../ws/client.js';
import type { CommandUpdate, TurnError } from '../../ws/wire.generated.js';
import { trimHistoryFile } from '../../utils/history.js';
import { randomLocalId, renderModel, stripProviderPrefix } from './helpers.js';
import { forgetCompaction, handleChatResponse, offSelectedBranch, selectBranch, showText } from './wsHandlers/handleChatResponse.js';
import { isControlError } from '../../commands/controlRequests.js';
import { changedTask } from './wsHandlers/streamingHelpers.js';
import { handleChannelTurn } from './wsHandlers/handleChannelTurn.js';
import type { TranscriptRows } from './transcriptRows.js';
import { isAuto } from '../../../../web/lib/models/auto-model.ts';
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
import { refreshConversations } from '../../commands/handler.js';
import { formatJobResourceMessage } from '../../commands/jobResource.js';
import { tr } from '../../i18n.js';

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
  setActivity: React.Dispatch<React.SetStateAction<Activity | null>>;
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
  /** The conversation shown is a private chat. */
  learnPrivate: (sessionId: string) => void;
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
  transcript: TranscriptRows;
  /** Without the alternate screen what was written stays: a page put above it would write all of it again. */
  isInline: boolean;
  isElsewhere: (sessionId: string) => boolean;
  isDraft: (sessionId: string) => boolean;
  stored: (sessionId: string) => void;
  holdRef: React.MutableRefObject<QueueHold | null>;
  setHold: (hold: QueueHold | null) => void;
  identifyAdmittedBranch: (sid: string, branch?: string) => void;
  selectQueueBranch: (sid: string, branch: unknown, source: 'read' | 'checkout') => void;
}

/** The `session_loaded` frame's data as the REPL reads it. */
interface LoadedSession extends TranscriptPage {
  id?: string;
  request_id?: string | null;
  run_seq?: number;
  run_active?: boolean;
  /** A restarted Worker has not decided whether an interrupted turn goes on. */
  restart_undecided?: boolean;
  title?: string;
  provider_info?: { model?: string };
  /** Its row as in the list of conversations. */
  summary?: { private?: boolean };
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
  /** Its answer can hold only what changed in the turns shown. */
  isSince?: boolean;
}

/** How long to wait before a failed read of the conversation is repeated. */
const LOAD_RETRY_MS = 1000;

/** A turn that ended because a reply named no running one. */
interface EndedTurn {
  sessionId: string;
  executionId: string | undefined;
  marked: boolean;
}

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

type OperationErrorEnvelopeCtx = Pick<WsEventsCtx, 'conversationId' | 'pushSystem'>;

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
    ? tr('This conversation no longer exists.', '此对话已不存在。')
    : unknownAction
    ? tr(`error: unknown action ${action}`, `错误：未知操作 ${action}`)
    : ev.data?.code === 'disk_full'
    ? tr(`error: the disk is full, so ${action} could not be saved. /storage shows what uses it.`, `错误：磁盘已满，无法保存 ${action}。/storage 可查看占用情况。`)
    : tr(`error: action ${action} failed`, `错误：操作 ${action} 失败`);
  ctx.pushSystem(text);
  return true;
}

export { handleRunningTaskEnvelope };

export function useWsEvents(ctx: WsEventsCtx) {
  const ctxRef = useRef(ctx);
  ctxRef.current = ctx;
  const reads = useRef({
    /** Read the conversation again. `notice` is a line shown already, which the read would take away. */
    reload: (_notice?: string) => {}, retire: () => {}, cancelRefresh: () => {},
    /** Read the turns before those held; false when there are none, or the read failed. */
    older: async (): Promise<boolean> => false,
  });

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
      mode: RunCheck['mode'] = 'recover', retries = 0, isBack = false,
    ) => {
      if (c.turn.checkingOut || sessionId !== c.conversationId) return;
      if (mode === 'refresh' && (c.turn.waitingForView || c.holdRef.current)) mode = 'recover';
      // The read this one replaces has not said it yet.
      notice ??= check?.sessionId === sessionId ? check.notice : undefined;
      retire();
      const requestId = randomLocalId();
      // After a lost connection only what changed meanwhile is read.
      const since = isBack ? c.transcript.position : undefined;
      if (isBack) c.transcript.loseTouch();
      check = { sessionId, requestId, notice, mode, retries, isSince: !!since,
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
      client.send({ action: 'load_session', session_id: sessionId, request_id: requestId, history_version: 3, ...(since ? { since } : {}) });
    };

    // The page reads under way: the newest one after an update was lost, and
    // the one before what is held.
    let repair: string | undefined;
    let older: { requestId: string; read: Promise<boolean>; settle: (done: boolean) => void } | undefined;
    /** Before this no older page is asked for: the last one failed. */
    let olderFrom = 0;
    let wholeRead = {};
    const forgetPages = () => {
      repair = undefined;
      older?.settle(false);
      older = undefined;
    };
    const readNewest = (c: WsEventsCtx) => {
      if (repair || check || !c.conversationId || client.getState() !== 'connected') return;
      repair = randomLocalId();
      client.send({
        action: 'load_session', session_id: c.conversationId, request_id: repair, history_version: 3, history_latest: true,
      });
    };
    reads.current.older = () => {
      const c = ctxRef.current;
      const before = c.transcript.before;
      if (older) return older.read;
      if (!before || !c.conversationId || check || Date.now() < olderFrom || client.getState() !== 'connected') return Promise.resolve(false);
      let settle: (done: boolean) => void = () => {};
      const read = new Promise<boolean>((resolve) => { settle = resolve; });
      older = { requestId: randomLocalId(), read, settle };
      client.send({
        action: 'load_session', session_id: c.conversationId, request_id: older.requestId, history_version: 3, history_before: before,
      });
      return read;
    };
    /** Inline, older pages are read at once and shown together with the newest one. */
    const loadShown = (c: WsEventsCtx, data: LoadedSession, own: boolean, running?: boolean) => {
      const { transcript } = c;
      const asked = wholeRead = {};
      if (c.isInline) transcript.withhold(true);
      transcript.load(data, own, running);
      if (!c.isInline) return;
      void (async () => {
        while (transcript.before && await reads.current.older());
        if (asked !== wholeRead) return;
        const isFailed = !!transcript.before && c.conversationId === ctxRef.current.conversationId && client.getState() === 'connected';
        transcript.withhold(false);
        if (isFailed) c.pushSystem(tr('The older messages could not be read.', '未能读取更早的消息。'));
      })();
    };
    /** The answer to a page read, or its failure. */
    const pageAnswered = (c: WsEventsCtx, requestId: unknown, page?: TranscriptPage, canRepeat = true): boolean => {
      if (typeof requestId !== 'string') return false;
      if (requestId === repair) {
        repair = undefined;
        if (page) c.transcript.merge(page);
        else if (canRepeat) setTimeout(() => readNewest(ctxRef.current), LOAD_RETRY_MS).unref?.();
        return true;
      }
      if (requestId !== older?.requestId) return false;
      const { settle } = older;
      older = undefined;
      if (page) c.transcript.prepend(page);
      else {
        // The turn it was asked by may be gone: the newest page says what is held.
        olderFrom = Date.now() + LOAD_RETRY_MS;
        if (canRepeat) readNewest(c);
      }
      settle(!!page);
      return true;
    };
    /** Rows, updates and text of the conversation shown. */
    const applyTranscript = (c: WsEventsCtx, ev: WsEnvelope): boolean => {
      if (ev.type === 'session_history_page') {
        if (ev.data.id === c.conversationId) pageAnswered(c, ev.data.request_id, ev.data);
        return true;
      }
      if (ev.type === 'transcript_gap' || ev.type === 'view_closed') {
        if (ev.data.session_id === c.conversationId) readNewest(c);
        return true;
      }
      if (ev.type !== 'transcript_update') return false;
      if (ev.data.session_id !== c.conversationId || ev.data.view !== c.conversationId) return true;
      const { read, calls } = c.transcript.update(ev.data);
      const call = calls.at(-1);
      if (call && c.turn.busy) {
        const input = typeof call.input === 'string' ? call.input : undefined;
        c.setActivity(a => a ? { ...a, verb: `Calling ${call.tool}`, detail: input?.slice(0, 50) } : a);
      }
      if (read === 'page') readNewest(c);
      else if (read && !check) checkRun(c, c.conversationId);
      return true;
    };

    reads.current.retire = () => {
      retire();
      decidedSeq = 0;
      ended = undefined;
      cutOff = undefined;
      operationId = undefined;
      forgetPages();
    };
    reads.current.reload = (notice) => {
      const c = ctxRef.current;
      if (c.conversationId && client.getState() === 'connected') checkRun(c, c.conversationId, notice);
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
        c.turn.reject('unconfirmed', lost ? MAY_HAVE_ARRIVED() : NOT_ANSWERED());
        // The Worker may have it all the same: show the turn if one runs.
        if (!lost) checkRun(c, sessionId, NOT_ANSWERED());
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
      const canRepeat = error.retryable === true || error.code === 'handler_error' || error.code === 'disk_full';
      if (pageAnswered(c, error.request_id, undefined, canRepeat)) return true;
      const asked = check;
      if (!asked?.requestId || asked.sessionId !== error.session_id || asked.sessionId !== c.conversationId
        || error.request_id !== asked.requestId) return true;
      if (asked.mode === 'refresh') { retire(); return true; }
      if (canRepeat) {
        retryRead(asked);
        return true;
      }
      const lost = c.turn.unanswered?.lost;
      const missing = error.code === 'session_not_found';
      if (lost) {
        c.turn.reject('unconfirmed', c.isDraft(asked.sessionId) ? (missing ? NOT_RECEIVED() : MAY_HAVE_ARRIVED()) : undefined);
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

    /** Show what a read says, and which turn it says is running. */
    const restoreTranscript = (c: WsEventsCtx, data: LoadedSession, asked?: RunCheck) => {
      const sessionId = data.id!;
      const { turn, transcript } = c;
      const shown = transcript.streaming;
      const previousId = turn.executionId;
      const previousReply = turn.replyId ?? replyIdOf(turn.messageId);
      const isStored = data.turns?.some((stored) => stored.rows.some((row) => row.id === (previousReply ?? shown?.id)));
      const task = data.run_task;
      operationId = undefined;
      forgetPages();
      if (task?.execution_id) {
        const own = task.execution_id === previousId;
        if (previousId && !own) c.finishTurn();
        const restored = turn.restore({
          ...task, session_id: sessionId, run_seq: data.run_seq, reply_id: task.reply_id ?? undefined,
        }, asked?.resume === task.execution_id);
        if (!restored) return;
        loadShown(c, data, own, true);
        if (shown && !own && !isStored) c.pushSystem(REPLY_INTERRUPTED());
        c.setActivity(runningActivity);
        ended = undefined;
      } else if (asked || data.run_active === false || task) {
        loadShown(c, data, false);
        const marked = (!isStored && !!(shown || previousReply)) || (!!previousId && previousId === cutOff);
        if (marked) c.pushSystem(REPLY_INTERRUPTED());
        ended = previousId || shown ? { sessionId, executionId: previousId, marked } : undefined;
        forgetCompaction(sessionId);
        c.finishTurn();
        if (task || data.run_active === true) {
          // Rewind and compaction operations do not have an execution to stop.
          operationId = task?.op_id || task?.msg_id;
          hold(c, sessionId, 'load');
        }
      } else {
        transcript.leave();
        loadShown(c, data, false);
      }
      if (asked?.notice) c.pushSystem(asked.notice);
    };

    const off = client.on((ev: WsEnvelope) => {
      const c = ctxRef.current;
      if (c.listOpen) {
        c.setConversations((list) => applyListFrame(list, ev));
        if (ev.type === 'sessions_list' && ev.broadcast) refreshConversations(client);
        // These frames speak of one branch only: the Worker says which conversations still have a run on any.
        if (/^(?:branch_running_task|(?:branch_)?running_task_clear)$/.test(ev.type)) client.send({ action: 'get_running_sessions' });
      }
      const markSessionLive = (convId?: string) => {
        if (!convId) return;
        c.setSessionLiveByConv((m) => ({ ...m, [convId]: true }));
      };
      if (ev.type === 'execution.command.updated') handleCommandSnapshot(ev, c);
      // Session command errors are consumed by the original request listener.
      if (isControlError(ev)) return;
      if (applyTranscript(c, ev) || handleJobEnvelope(ev, c) || checkFailed(c, ev)) {
        return;
      } else if (ev.type === 'worker_capabilities') {
        const sid = c.turn.pending?.sessionId;
        const message = c.turn.unanswered;
        if (!sid || !message?.lost || sid !== c.conversationId || c.isElsewhere(sid)
          || !client.hasCapability(REPEAT_SEND)) return;
        if (message.attempts >= SEND_ATTEMPTS || c.turn.stop.commandId) {
          c.turn.reject('unconfirmed', c.isDraft(sid) ? MAY_HAVE_ARRIVED() : undefined);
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
            c.pushSystem(REPLY_INTERRUPTED());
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
          || (c.turn.hydrated && c.turn.clears(ev.data) && c.transcript.streaming))) {
        checkRun(c, ev.data.session_id);
        return;
      } else if (isChatError(ev)) {
        if (c.turn.controlRefused(ev, c.pushSystem)) return;
        const sid = c.turn.pending?.sessionId;
        const answer = c.turn.answer(ev);
        if (!sid || !answer) return;
        if (answer.refused) {
          c.turn.reject('refused', tr(`${answer.refused} It is back in the input.`, `${answer.refused} 消息已放回输入框。`));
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
        if (ev.data.first_read) c.transcript.merge(ev.data.first_read as unknown as TranscriptPage);
        else if (!c.transcript.isRead) readNewest(c);
      } else if (ev.type === 'execution.updated') {
        const execution = ev.execution;
        if (execution && c.turn.observe(execution) && terminalStatus(execution.status)) {
          c.transcript.close();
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
        if (data.type === 'stream_event' && data.session_id === c.conversationId && !showText(data, c.transcript)) readNewest(c);
        const ownsTurn = ['result', 'error', 'local_command', 'status', 'stream_event'].includes(data.type);
        if (selected && ownsTurn && !c.turn.acceptsResponse(data)) return;
        if (selected && data.type === 'error' && c.turn.pending && !offSelectedBranch(data.branch_id, c.conversationId)) {
          const sid = c.turn.pending.sessionId;
          const detail = String(data.content || data.code || tr('the Worker refused it.', 'Worker 拒绝了请求。'));
          // Another computer's turn that failed on its way back may have started.
          const elsewhere = Boolean((data as TurnError).machine_id);
          const reason = elsewhere ? `${FAILED_UNANSWERED()} (${detail})` : refused(detail);
          if (data.code === 'branch_config_conflict') {
            // The selected branch may have changed elsewhere. Keep the
            // rejected message in its own queue until explicitly edited.
            c.turn.reject('refused');
            c.pushSystem(tr(`Not sent: ${detail}`, `未发送：${detail}`));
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
      } else if (ev.type === 'settings') {
        c.setSettingsRows(((ev as { data?: SettingRow[] }).data) ?? []);
      } else if (ev.type === 'setting_result') {
        const d = (ev as {
          data: { key: string; applied?: string; value?: unknown; note?: string; error?: string };
        }).data;
        if (d.error) {
          c.pushSystem(`[${tr('settings', '设置')}] ${d.key}: ${d.error}`);
        } else {
          c.setSettingsRows((rows) =>
            rows.map((r) => (r.key === d.key ? { ...r, value: d.value } : r)));
          // The token limit's default follows whether this share is the user's own.
          if (d.key === 'context.auto_compact_percent') {
            client.send({ action: 'get_settings', session_id: c.conversationId });
          }
          const when = d.applied === 'next_start' ? tr(' — takes effect next start', ' — 下次启动时生效') : '';
          c.pushSystem(tr(`[settings] ${d.key} saved${when}${d.note ? ` (${d.note})` : ''}`, `[设置] 已保存 ${d.key}${when}${d.note ? ` (${d.note})` : ''}`));
        }
      } else if (ev.type === 'attended_changed') {
        // Three-surface sync: another surface (or this one) toggled whether
        // the agent may ask questions. Reflect it so the user sees the mode.
        const d = (ev as { data: { attended?: boolean } }).data;
        c.pushSystem(`[${tr('mode', '模式')}] ${d.attended ? tr('attended — the agent may ask you questions', '有人值守 — Agent 可以向你提问')
          : tr('unattended — questions are withheld', '无人值守 — 不会提问')}`);
      } else if (ev.type === 'channel_accounts') {
        c.setChannelAccounts((ev.data ?? []) as ChannelAccountRow[]);
      } else if (ev.type === 'channel_account_added') {
        const data = (ev as { data: { ok?: boolean; channel?: string; account_id?: string; error?: string } }).data;
        if (data?.ok) {
          c.pushSystem(
            tr(`Account added: ${data.channel}:${data.account_id}.\n`, `已添加账号：${data.channel}:${data.account_id}。\n`) +
            tr(`Next: /attach ${data.channel} ${data.account_id} <peer-id>\n`, `下一步：/attach ${data.channel} ${data.account_id} <peer-id>\n`) +
            tr(`to bind a contact to the current session.`, '将联系人绑定到当前对话。'),
          );
          client.send({ action: 'list_channel_accounts' });
        } else {
          c.pushSystem(tr(`Failed to add account: ${data?.error ?? tr('unknown error', '未知错误')}`, `添加账号失败：${data?.error ?? tr('unknown error', '未知错误')}`));
        }
      } else if (ev.type === 'spawn_job_result') {
        const d = ev.data as { job_id?: string; status?: string; error?: string };
        c.pushSystem(d.error
          ? tr(`[job] spawn failed: ${d.error}`, `[任务] 启动失败：${d.error}`)
          : tr(`[job] spawned ${d.job_id ?? '?'} (${d.status ?? 'pending'})`, `[任务] 已启动 ${d.job_id ?? '?'}（${d.status ?? 'pending'}）`));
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
          c.setQrAscii(data.ascii ?? tr('(QR rendering not available — install qrcode)', '（无法显示二维码 — 请安装 qrcode）'));
          c.setQrStatus(tr(`Waiting for scan… (URL: ${data.url ?? ''})`, `正在等待扫码…（URL：${data.url ?? ''}）`));
        } else if (phase === 'scanned') {
          c.setQrStatus(tr('Scanned. Tap "confirm" on your phone.', '已扫码。请在手机上点击“确认”。'));
        } else if (phase === 'confirmed') {
          c.setQrStatus(tr('Confirmed. Saving credentials…', '已确认，正在保存凭据…'));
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
            tr(`✅ Logged in to ${data.channel ?? '?'}:${data.account_id ?? '?'} `, `✅ 已登录 ${data.channel ?? '?'}:${data.account_id ?? '?'}，`) +
            tr(`and bound this conversation to receive every inbound message.\n`, '并已将此对话绑定为接收所有消息的对话。') +
            tr(`Switch later via /channel.`, '以后可用 /channel 切换。'),
          );
          c.setPickerKind(null);
          c.setChosenChannel(undefined);
          c.setChosenAccount(undefined);
        } else if (phase === 'expired') {
          c.pushSystem(tr('QR code expired. Try /channel again.', '二维码已过期。请重新执行 /channel。'));
          c.setQrAscii(undefined);
          c.setQrStatus(undefined);
          c.setPickerKind(null);
        } else if (phase === 'error') {
          c.pushSystem(tr(`QR login failed: ${data.message ?? tr('unknown error', '未知错误')}`, `扫码登录失败：${data.message ?? tr('unknown error', '未知错误')}`));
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
          c.pushSystem(tr(`No matches for "${data.query}".`, `没有与“${data.query}”匹配的内容。`));
        } else {
          c.setPickerKind('context_search_results');
        }
      } else if (ev.type === 'channel_bindings') {
        const data = ev.data ?? [];
        const lines = data.length === 0
          ? [tr('(no channel bindings)', '（没有渠道绑定）')]
          : data.map((b: { agent_id?: string; match?: { channel?: string; account_id?: string; peer?: string } }) =>
              `  ${b.match?.channel ?? '*'}:${b.match?.account_id ?? '*'}:${b.match?.peer ?? '*'} → ${b.agent_id ?? '?'}`,
            );
        c.pushSystem(tr(`Channel bindings:\n${lines.join('\n')}`, `渠道绑定：\n${lines.join('\n')}`));
      } else if (ev.type === 'session_aliases') {
        const data = ev.data ?? [];
        // Cache the raw rows so the channel-binding picker can
        // show "you'll overwrite X" hints without re-fetching.
        c.sessionAliasesRef.current = data;
        if (c.sessionAliasesPrintRef.current) {
          c.sessionAliasesPrintRef.current = false;
          const lines = data.length === 0
            ? [tr('(no session aliases)', '（没有对话别名）')]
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
          c.pushSystem(tr(`Session aliases:\n${lines.join('\n')}`, `对话别名：\n${lines.join('\n')}`));
        }
      } else if (ev.type === 'session_alias_changed') {
        const d = ev.data;
        // Server kicks one of these on every successful attach /
        // detach. The replaced field carries "you just overwrote
        // X" awareness — the whole point of the attach() refactor.
        if (d?.action === 'attached' && d.replaced) {
          const r = d.replaced;
          c.pushSystem(
            tr(`⚠️  Replaced previous binding `, '⚠️ 已替换之前的绑定 ') +
            `${r.channel ?? '?'}:${r.account_id ?? '?'}:` +
            `${r.peer?.id ?? '?'} → ${r.session_id ?? '?'}. ` +
            tr(`Use /aliases to inspect.`, '用 /aliases 查看。'),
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
        const whole = c.transcript.whole(data);
        const changedBranch = offSelectedBranch(data.active_branch_id ?? undefined, data.id);
        // Another branch takes the place of what is shown, so it is read from its first page.
        if (!whole || (changedBranch && asked?.isSince)) {
          checkRun(c, data.id, asked?.notice, asked?.mode);
          return;
        }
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
          const reason = c.isDraft(data.id) && !data.active_branch_id ? MAY_HAVE_ARRIVED() : undefined;
          c.turn.reject('unconfirmed', reason);
          asked.notice = reason;
        }
        if (!changedBranch && c.turn.awaitingLocalReply) return;
        if (!c.turn.ordered(data.run_seq)) {
          if (asked) checkRun(c, data.id, asked.notice, asked.mode);
          return;
        }
        if (changedBranch) {
          c.turn.detach();
          c.transcript.leave();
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

        restoreTranscript(c, { ...data, ...whole }, asked);
        if (data.summary?.private) c.learnPrivate(data.id);
      } else if (ev.type === 'model_switched') {
        if (ev.data?.model) c.setModel(ev.data.model);
        c.pushSystem(
          isAuto(ev.data?.provider) ? tr('Switched to Auto: one of your enabled models is picked for each message.', '已切换为 Auto：每条消息从已启用的模型中自动选择。')
            : tr(`Switched model → ${ev.data?.provider ?? '?'}:${ev.data?.model ?? '?'}`, `已切换模型 → ${ev.data?.provider ?? '?'}:${ev.data?.model ?? '?'}`),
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
          if (task) c.transcript.board(task.board, task.title);
        }
      } else if (ev.type === 'question.asked') {
        // runtime.ask / confirm / approval — backend paused a function
        // and needs the user to decide. Enqueue (dedupe by id, so a
        // reconnect replay doesn't double-add) and surface the queue
        // head in the input slot as the `question` picker. Mirrors the
        // web composer's enqueueDecision (use-ws.ts).
        // Every client gets it: another conversation's is asked there, and
        // reading that conversation brings it again.
        const decision = ev.data?.session_id && ev.data.session_id !== c.conversationId ? null : decisionFromFrame(ev.data);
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
        const msg = action ? tr(`not authorized: ${action}`, `未授权：${action}`) : ev.data?.message;
        if (!msg) return;
        c.pushSystem(`${tr('error:', '错误：')} ${msg}`);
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
      if (state === 'connected' && current.listOpen) refreshConversations(client);
      if (state === 'connected' && current.conversationId) {
        checkRun(current, current.conversationId, undefined, current.turn.waitingForView ? 'recover' : 'open', 0, true);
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
  // The Worker sends the changes of a conversation until it is told not to.
  useEffect(() => {
    const { client } = ctxRef.current;
    const id = ctx.conversationId;
    return () => {
      if (id && client.getState() === 'connected') client.send({ action: 'close_view', session_id: id, view: id });
    };
  }, [ctx.conversationId]);
  return reads.current;
}

// Re-export PendingAttach so REPL.tsx can import everything from
// useWsEvents without also importing types.ts a second time.
export type { PendingAttach };
