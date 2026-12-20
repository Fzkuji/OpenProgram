/**
 * useWsEvents — registers the WS message handler for REPL.
 *
 * Latest Ref Pattern: effect re-registers only on client change.
 * All ctx fields are read via ctxRef so the handler always sees
 * current state without needing exhaustive-deps.
 */
import { useEffect, useRef } from 'react';
import {
  BackendClient,
  WsEnvelope,
  StatsEnvelope,
  ConnectionState,
  JobResource,
  JobResourceView,
  JobRow,
} from '../../ws/client.js';
import { Turn, type TurnBlock } from '../../components/Turn.js';
import { trimHistoryFile } from '../../utils/history.js';
import { randomLocalId, renderModel, stripProviderPrefix } from './helpers.js';
import { handleChatResponse, offSelectedBranch, selectBranch } from './wsHandlers/handleChatResponse.js';
import { branchDeletedOutcome, type BranchDeletedData } from './wsHandlers/branchDeleted.js';
import { attachTodoBoard, changedTask } from './wsHandlers/streamingHelpers.js';
import { handleChannelTurn } from './wsHandlers/handleChannelTurn.js';
import { applyListFrame, type ConversationList } from './conversationList.js';
import { decisionFromFrame, enqueueDecision } from './questionDecision.js';
import type { SettingRow } from '../../components/SettingsPanel.js';
import type {
  Activity,
  AgentInfo,
  BranchRow,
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
import { PERMISSION_MODES } from './types.js';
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
    const turnId = `loaded-${sessionId ?? 's'}-${i}`;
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
  setBranchesList: React.Dispatch<React.SetStateAction<BranchRow[]>>;
  setConversationTitle: React.Dispatch<React.SetStateAction<string | undefined>>;
  setConnState: React.Dispatch<React.SetStateAction<ConnectionState>>;
  setThinkingEffort: React.Dispatch<React.SetStateAction<ThinkingEffort>>;
  setPermissionMode: React.Dispatch<React.SetStateAction<PermissionMode>>;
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
  executionIdRef: React.MutableRefObject<string | undefined>;
  executionVersionRef: React.MutableRefObject<number | undefined>;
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
    const data = ev.data ?? ev;
    const execution = data.execution as Record<string, unknown> | undefined;
    const command = data.command as Record<string, unknown> | undefined;
    const event_cursor = data.event_cursor as { next_sequence?: number } | undefined;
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
              event_cursor: event_cursor as JobResourceView["event_cursor"],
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

type RunningTaskEnvelopeCtx = Pick<
  WsEventsCtx,
  'conversationId' | 'executionIdRef' | 'executionVersionRef' | 'setStreaming'
>;

type OperationErrorEnvelopeCtx = Pick<
  WsEventsCtx,
  'conversationId' | 'finishTurn' | 'setCommitted'
>;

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
  const rawSessionId = ev.data?.session_id;
  const sessionId = safeOperationMetadata(rawSessionId);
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
  const sessionMatches = sessionId !== undefined
    ? sessionId === ctx.conversationId
    : (rawSessionId === undefined || rawSessionId === null)
      && ctx.conversationId === undefined;
  if (action === 'chat' && sessionMatches) ctx.finishTurn();
  return true;
}

export function handleRunningTaskEnvelope(
  ev: WsEnvelope,
  ctx: RunningTaskEnvelopeCtx,
): boolean {
  if (ev.type !== 'running_task') return false;
  if (ev.data.session_id !== ctx.conversationId) return true;
  const executionId = ev.data.execution_id;
  if (executionId) {
    ctx.executionIdRef.current = executionId;
    if (typeof ev.data.status_version === 'number') {
      ctx.executionVersionRef.current = ev.data.status_version;
    }
    ctx.setStreaming((streaming) => (
      streaming ? { ...streaming, executionId } : streaming
    ));
  }
  return true;
}

export function useWsEvents(ctx: WsEventsCtx): void {
  const ctxRef = useRef(ctx);
  ctxRef.current = ctx;

  useEffect(() => {
    const { client } = ctxRef.current;

    const off = client.on((ev: WsEnvelope) => {
      const c = ctxRef.current;
      if (c.listOpen) c.setConversations((list) => applyListFrame(list, ev));
      const markSessionLive = (convId?: string) => {
        if (!convId) return;
        c.setSessionLiveByConv((m) => ({ ...m, [convId]: true }));
      };
      if (ev.type === 'execution.command.updated') {
        // A refusal carries the execution's current version; keep it, so
        // the next command goes out at it. The jobs view reads the frame too.
        const command = ev.command ?? ev.data?.command;
        const snapshot = command?.latest_snapshot;
        if (
          command?.status === 'rejected'
          && snapshot
          && snapshot?.execution_id === c.executionIdRef.current
          && typeof snapshot.status_version === 'number'
        ) {
          c.executionVersionRef.current = snapshot.status_version;
        }
      }
      if (handleJobEnvelope(ev, c)) {
        return;
      } else if (handleOperationErrorEnvelope(ev, c)) {
        return;
      } else if (handleRunningTaskEnvelope(ev, c)) {
        return;
      } else if (ev.type === 'chat_ack') {
        c.setConversationId(ev.data.session_id);
        const executionId = ev.data.execution_id;
        if (executionId) {
          c.executionIdRef.current = executionId;
          if (typeof ev.data.status_version === 'number') {
            c.executionVersionRef.current = ev.data.status_version;
          }
          c.setStreaming((s) => (s ? { ...s, executionId } : s));
        }
      } else if (ev.type === 'execution.updated') {
        const execution = ev.execution;
        const currentId = c.executionIdRef.current;
        if (execution?.execution_id && currentId && execution.execution_id === currentId) {
          if (typeof execution.status_version === 'number') {
            c.executionVersionRef.current = execution.status_version;
          }
          if (
            execution.status === 'cancelled'
            || execution.status === 'failed'
            || execution.status === 'interrupted'
            || execution.status === 'completed'
            || execution.status === 'error'
          ) {
            c.finishTurn();
          }
        }
      } else if (ev.type === 'chat_response') {
        handleChatResponse(ev.data, c, markSessionLive);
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
      } else if (ev.type === 'branches_list') {
        const data = (ev as { data: { branches?: BranchRow[]; active?: string } }).data;
        c.setBranchesList(data?.branches ?? []);
      } else if (ev.type === 'branch_renamed' || ev.type === 'branch_deleted'
                 || ev.type === 'branch_checked_out' || ev.type === 'branch_name_deleted') {
        // Any structural change re-fetches the list so the picker /
        // any UI reading branchesList stays consistent.
        const sid = (ev as { data?: { session_id?: string } }).data?.session_id;
        const switched = (ev as { data?: { ok?: boolean; active_branch_id?: string } }).data;
        if (ev.type === 'branch_deleted' && sid && sid === c.conversationId) {
          const outcome = branchDeletedOutcome((ev as { data: BranchDeletedData }).data);
          c.pushSystem(outcome.text);
          if (outcome.reload) client.send({ action: 'load_session', session_id: sid });
        }
        if (ev.type === 'branch_checked_out' && sid && switched?.ok) {
          // The turn on the branch left runs on out of view; the reload
          // that follows shows the branch entered and its run.
          selectBranch(sid, switched.active_branch_id);
          if (sid === c.conversationId) {
            c.setStreaming(null);
            c.finishTurn();
          }
        }
        if (sid) client.send({ action: 'list_branches', session_id: sid });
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
        // Server reply to {action:'load_session'} — transcript + the
        // per-session settings (tools/effort/permission) to restore.
        const data = ev.data as {
          id?: string;
          title?: string;
          messages?: LoadedMessage[];
          provider_info?: { model?: string };
          settings?: {
            thinking_effort?: ThinkingEffort | null;
            permission_mode?: PermissionMode | null;
          };
          active_branch_id?: string | null;
          run_task?: { execution_id?: string; status_version?: number } | null;
        };
        if (data.id) c.setConversationId(data.id);
        if (data.id) selectBranch(data.id, data.active_branch_id);
        // The selected branch's running turn, so Esc stops that one.
        if (data.run_task?.execution_id) {
          c.executionIdRef.current = data.run_task.execution_id;
          if (typeof data.run_task.status_version === 'number') {
            c.executionVersionRef.current = data.run_task.status_version;
          }
        }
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

        c.setCommitted(hydrateLoadedMessages(data.id, data.messages));
        c.setStreaming(null);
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
        if ((!d.session_id || d.session_id === c.conversationId) && !offSelectedBranch(d, c.conversationId)) {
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
        const id = ev.data?.id ? String(ev.data.id) : '';
        if (id) {
          c.setPendingDecisions((arr) => {
            const next = arr.filter((p) => p.id !== id);
            c.setPickerKind((pk) =>
              pk === 'question' && next.length === 0 ? null : pk);
            return next;
          });
        }
      } else if (ev.type === 'error') {
        const data = (ev as { data?: { message?: string } }).data;
        const msg = data?.message ?? 'unknown error';
        c.setCommitted((m) => [...m, { id: `e-${Date.now()}`, role: 'system', text: `error: ${msg}` }]);
        c.finishTurn();
      }
    });
    const onConnection = (state: ConnectionState) => {
      const current = ctxRef.current;
      current.setConnState(state);
      if (state === 'connected' && current.conversationId) {
        client.send({ action: 'load_session', session_id: current.conversationId });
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
    };
  }, [ctx.client]);
}

// Re-export PendingAttach so REPL.tsx can import everything from
// useWsEvents without also importing types.ts a second time.
export type { PendingAttach };
