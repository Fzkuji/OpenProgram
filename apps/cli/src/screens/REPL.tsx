import { usePermissionSetting } from './repl/usePermissionSetting.js';
import { useVimSetting } from '../utils/vimSetting.js';
import { SimpleViewContext, useInterfaceView } from '../utils/interfaceView.js';
import React, { useCallback, useEffect, useState, useRef } from 'react';
import { watch, writeFileSync } from 'fs';
import { basename, dirname } from 'path';
import { Box, Text, useApp, useCoveredText, useInput } from '../runtime/index';
import type { ScrollBoxHandle } from '../runtime/index';
import { Shell, ModalHost, ToastHost } from '../ui/index.js';
import { StatsEnvelope, ConnectionState } from '../ws/client.js';
import type { ChatCommand, ForkCommand } from '../ws/wire.generated.js';
import { BottomBar } from '../components/BottomBar.js';
import { GoalStatus } from '../components/GoalStatus.js';
import { ResearchStatus } from '../components/ResearchStatus.js';
import { SideQuestionPanel } from '../components/SideQuestionPanel.js';
import { StatusLine } from '../components/StatusLine.js';
import { Messages } from '../components/Messages.js';
import { Spinner } from '../components/Spinner.js';
import { TranscriptViewport } from '../components/TranscriptViewport.js';
import { PromptInput } from '../components/PromptInput/PromptInput.js';
import { announceHiddenSecrets } from '../commands/redactionCommand.js';
import { handleSlash, THINKING_EFFORTS } from '../commands/handler.js';
import { handleWorkSlash } from '../commands/workCommands.js';
import { applySessionChoice, handleDomainSlash, waitsForTurn, type SessionPickerContext } from '../commands/domainCommands.js';
import {
  loadBackendCommands,
  findBackendCommand,
  invokeBackendCommand,
} from '../commands/registry.js';
import { getDraft, setDraft } from '../utils/draftStore.js';
import { LEFT_UNANSWERED, MAY_HAVE_ARRIVED, NOT_SENT, REPEAT_SEND, activityText, type SentMessage } from './repl/sentMessage.js';
import { loadHistory, appendHistory } from '../utils/history.js';
import { copyToClipboard } from '../utils/clipboard.js';
import { exportRendered } from '../utils/exportFile.js';
import { exportTarget } from '../utils/fileCompletions.js';
import { useTheme } from '../theme/ThemeProvider.js';
import { isThemeSetting } from '../theme/themes.js';
import type {
  REPLProps,
  AgentInfo,
  Activity,
  BranchRow,
  ChannelActivity,
  HarnessRow,
  PickerKind,
  PendingAttach,
  ProjectRow,
  SessionAliasRow,
  ChannelAccountRow,
  ChannelForms,
  RegisterForm,
  SearchResultRow,
  ThinkingEffort,
  PermissionMode,
} from './repl/types.js';
import { DEFAULT_PERMISSION_MODE, PERMISSION_MODES } from './repl/types.js';
import { ChannelActivityFeed } from '../components/ChannelActivityFeed.js';
import type { SettingRow } from '../components/SettingsPanel.js';
import type { JobRow } from '../ws/client.js';
import { randomLocalId, renderModel } from './repl/helpers.js';
import { stopForeground } from './repl/cancelExecution.js';
import { useTurnQueue } from './repl/useTurnQueue.js';
import { useWaitingMessages } from './repl/useWaitingMessages.js';
import { TurnLifecycle } from './repl/turnLifecycle.js';
import { compactionOperation, selectBranch } from './repl/wsHandlers/handleChatResponse.js';
import { recordingLabel, TranscriptRows, type Drawn } from './repl/transcriptRows.js';
import { buildPickerNode } from './repl/pickerRouter.js';
import { EMPTY_LIST, type ConversationList } from './repl/conversationList.js';
import { useShownConversation } from './repl/useShownConversation.js';
import { useWsEvents } from './repl/useWsEvents.js';
import { PanelHost, type OpenPanel } from './repl/panels/index.js';
import { namedModel, readModels } from './repl/panels/ModelPanel.js';
import { useRunningCount } from './repl/panels/RunningPanel.js';
import { useFolderNotice } from './repl/panels/TrustPanel.js';
import { useLimitContinuation } from './repl/useLimitContinuation.js';
import { useLowDisk } from './repl/useLowDisk.js';
import { useOpenQuestions } from './repl/useOpenQuestions.js';
import { useSystemAccessWaits } from './repl/useSystemAccessWaits.js';
import { useModelChoice } from './repl/useModelChoice.js';
import { PRIVATE_ELSEWHERE, PRIVATE_LEFT_OVER, PRIVATE_STARTED, usePrivateChat } from './repl/usePrivateChat.js';
import { choiceLine, filesNote, useCompareModels } from './repl/useCompareModels.js';
import { useSideQuestions } from './repl/useSideQuestions.js';
import { isAuto } from '../../../web/lib/models/auto-model.ts';
import { setExitNotice } from '../utils/exitTasks.js';
import { backendBase, backendFetch } from '../utils/backend.js';
import { errorText } from '../utils/workerApi.js';
import { makeCredentialsClient } from '../utils/providerAccounts.js';
import { KeybindingsProvider } from '../keybindings/KeybindingsContext.js';
import { bindingMatches, keybindingsPath, loadBindings } from '../keybindings/resolve.js';
import { ToolExpansionContext } from '../components/tools/ToolRow.js';
import { enqueue, removeAt, takeAt, type QueuedMessage } from '../utils/messageQueue.js';
import {
  attachmentFromPath,
  buildOutgoing,
  mentionedAttachmentPaths,
  nextAttachmentNumber,
  type PendingAttachment,
} from '../utils/attachments.js';
import { EMPTY_CREDENTIALS, type CredentialList, type AddStarted } from '../utils/providerAccounts.js';
import { tr, useLanguage } from '../i18n.js';

export type { REPLProps } from './repl/types.js';

// An earlier visit to the same branch is still a different selection.
// Retire outstanding listeners synchronously, before React paints again.
function useControlScope() {
  const controller = useRef<AbortController | null>(null);
  controller.current ??= new AbortController();
  useEffect(() => () => controller.current?.abort(), []);
  return {
    signal: controller.current.signal,
    invalidate() {
      controller.current?.abort();
      controller.current = new AbortController();
    },
  };
}

export const REPL: React.FC<REPLProps> = ({
  client,
  initialAgent,
  initialConversation,
  altScreen = true,
  screenReader = false,
  startsPrivate = false,
}) => {
  const app = useApp();
  const isInline = !altScreen || screenReader;
  // Several frames can arrive before the next render: `transcript` already
  // holds what the last of them made of the rows.
  const [{ committed, streaming, limitedReply }, setDrawn] = useState<Drawn>({ committed: [], streaming: null });
  const [transcript] = useState(() => new TranscriptRows(setDrawn));
  const [agent, setAgent] = useState<string | undefined>(initialAgent);
  const [model, setModel] = useState<string | undefined>(undefined);
  const [conversationId, selectConversation] = useState<string | undefined>(initialConversation);
  const selectedId = useRef(initialConversation);
  const sessionScope = useControlScope();
  const viewScope = useControlScope();
  const pickerScope = useRef<SessionPickerContext | undefined>(undefined);
  const [activity, setActivity] = useState<Activity | null>(null);
  const [stats, setStats] = useState<StatsEnvelope['data'] | undefined>(undefined);
  const [tick, setTick] = useState(0);
  // Per-conversation token + context-window tracking. We key by session_id
  // so switching branches (resume / new / load_session) flips the
  // BottomBar indicator to that branch's own usage.
  const [tokensByConv, setTokensByConv] = useState<
    Record<string, { input?: number; output?: number }>
  >({});
  const [windowByConv, setWindowByConv] = useState<Record<string, number>>({});
  // Branch-level token stats from /api/sessions/{id}/tokens. Augments
  // the per-turn input/output already tracked via WS events with
  // cache_hit_rate / cache_read_total / source_mix for BottomBar pills.
  const [tokenStatsByConv, setTokenStatsByConv] = useState<
    Record<string, {
      current_tokens: number;
      context_window: number;
      cache_hit_rate: number;
      cache_read_total: number;
      source_mix: Record<string, number>;
    }>
  >({});
  const [history, setHistory] = useState<string[]>(() => loadHistory());
  const [conversationTitle, setConversationTitle] = useState<string | undefined>(undefined);
  const [promptDraft, setPromptDraft] = useState<string | undefined>(undefined);
  const [searchBaseDraft, setSearchBaseDraft] = useState('');
  const [contextSearchQuery, setContextSearchQuery] = useState('');
  const [searchResults, setSearchResults] = useState<SearchResultRow[]>([]);
  const [sessionLiveByConv, setSessionLiveByConv] = useState<Record<string, boolean>>({});
  // Ambient activity buffer for inbound channel turns (wechat/telegram/...)
  // landing on conversations the TUI is not currently focused on.
  // Populated by useWsEvents; rendered above BottomBar.
  const [channelActivityByConv, setChannelActivityByConv] = useState<
    Record<string, ChannelActivity>
  >({});
  const [bellEnabled, setBellEnabled] = useState(true);
  const [settingsRows, setSettingsRows] = useState<SettingRow[]>([]);
  const [jobsList, setJobsList] = useState<JobRow[]>([]);
  const [selectedJob, setSelectedJob] = useState<JobRow | null>(null);
  const [branchesList, setBranchesList] = useState<BranchRow[]>([]);
  const [conversations, setConversations] = useState<ConversationList>(EMPTY_LIST);
  const [pickerKind, setPickerKind] = useState<PickerKind>(null);
  const [pendingAttach, setPendingAttach] = useState<PendingAttach | null>(null);
  const [registerForm, setRegisterForm] = useState<RegisterForm>({});
  const { setThemeSetting, currentTheme, colors } = useTheme();
  useLanguage();
  const [channelAccounts, setChannelAccounts] = useState<
    Array<{ channel?: string; account_id?: string; configured?: boolean }>
  >([]);
  const [channelForms, setChannelForms] = useState<ChannelForms>({});
  const [chosenChannel, setChosenChannel] = useState<string | undefined>(undefined);
  // Per-provider account panel state (the in-TUI account manager): which
  // provider it manages, the fetched list, the account picked for the action
  // menu, the in-flight code-paste add (login URL + session awaiting a code),
  // and the in-flight login-mode add (new account name + chosen method).
  const [accountsProviderId, setAccountsProviderId] = useState<string>('claude-code');
  const [accountsState, setAccountsState] = useState<CredentialList>(EMPTY_CREDENTIALS);
  const [accountSelected, setAccountSelected] = useState<string | null>(null);
  const [accountPendingAdd, setAccountPendingAdd] = useState<AddStarted | null>(null);
  const [accountLogin, setAccountLogin] = useState<{ name: string; method: string } | null>(null);
  // Channel-binding scratch state — held while the user walks
  // through the channel→account→action→peer picker chain.
  const [chosenAccount, setChosenAccount] = useState<string | undefined>(undefined);
  // QR login progress: the ASCII art for the current QR + a status
  // message ("scanned", "waiting", etc.). Cleared when the picker
  // closes.
  const [qrAscii, setQrAscii] = useState<string | undefined>(undefined);
  const [qrStatus, setQrStatus] = useState<string | undefined>(undefined);
  const [agentsList, setAgentsList] = useState<AgentInfo[]>([]);
  const [harnessesList, setHarnessesList] = useState<HarnessRow[]>([]);
  const [projectsList, setProjectsList] = useState<ProjectRow[]>([]);
  // Permission tier for tool calls — the modes shared with the web Mode
  // menu. usePermissionSetting keeps it at the Worker's answer; a resumed
  // session restores its saved tier via session_loaded.
  const [permissionMode, setPermissionModeState] = useState<PermissionMode>(DEFAULT_PERMISSION_MODE);
  // Thinking effort cycle: off → minimal → low → medium → high → xhigh → max → ultra → persistent.
  const [thinkingEffort, setThinkingEffort] = useState<ThinkingEffort>('xhigh');
  // Fast mode (priority service tier) synced with session settings + fast.py capability.
  const [fastMode, setFastModeState] = useState<boolean>(false);
  const fastTouchedRef = useRef<boolean>(false);
  const pendingLoadNoticeRef = useRef<string | undefined>(undefined);
  const [connState, setConnState] = useState<ConnectionState>(client.getState());
  // Keys from the action table plus <state dir>/keybindings.json, read
  // again whenever the file changes (here, in the Web settings, by hand).
  const [keybindings, setKeybindings] = useState(() => loadBindings());
  const [recordingAction, setRecordingAction] = useState<string | null>(null);
  useEffect(() => {
    const path = keybindingsPath();
    let timer: NodeJS.Timeout | null = null;
    let watcher: ReturnType<typeof watch> | null = null;
    try {
      watcher = watch(dirname(path), (_event, name) => {
        if (name && name !== basename(path)) return;
        if (timer) clearTimeout(timer);
        timer = setTimeout(() => setKeybindings(loadBindings(path)), 100);
      });
    } catch {
      // No state directory yet: the defaults stand until the next start.
    }
    return () => { if (timer) clearTimeout(timer); watcher?.close(); };
  }, []);
  // Messages the Worker has not taken yet. Those it has are in `waiting`.
  const queue = useTurnQueue(conversationId);
  const { queued, setQueued } = queue;
  const privateChat = usePrivateChat(client, conversationId, startsPrivate && !initialConversation);
  const [panel, setPanel] = useState<OpenPanel | null>(null);
  const sideQuestions = useSideQuestions(client, (sessionId, row) => {
    if (panel?.kind === 'side_question' || selectedId.current !== sessionId) return;
    pushSystem(row.error ? tr(`Side question: ${row.error}`, `附带问题：${row.error}`) : tr('The side question is answered. /btw shows it.', '附带问题已回答。用 /btw 查看。'));
  });
  const compare = useCompareModels(client, conversationId, (sessionId, messageId) => {
    if (selectedId.current === sessionId) setPanel({ kind: 'compare', view: 'replies', messageId });
  });
  const limit = useLimitContinuation(client, conversationId, limitedReply);
  /** A recorded task chosen under /storage: it goes with the next message. */
  const nextRecording = useRef<{ id: string; steps: number } | null>(null);
  /** Most recently reverted assistant turn id on this conversation (for quick /redo). */
  const lastRevertedTurnRef = useRef<string | null>(null);
  const accessWait = useSystemAccessWaits(client, conversationId);
  const questions = useOpenQuestions(client, conversationId, setPickerKind);
  const modelChoice = useModelChoice(client, conversationId);
  useEffect(() => {
    if (!fastTouchedRef.current && modelChoice.serviceTier !== undefined) {
      setFastModeState(modelChoice.serviceTier === 'priority');
    }
  }, [modelChoice.serviceTier]);
  const runningCount = useRunningCount(client, conversationId, !!activity);
  const lowDisk = useLowDisk(client, !!activity, panel?.kind === 'storage');
  const queuedRef = useRef(queued);
  queuedRef.current = queued;
  const typedTextRef = useRef('');
  // The conversation made here that no Worker is known to have.
  const unstoredRef = useRef<string | undefined>(undefined);
  /** Counts the answers to a sent message and the ends of turns: the next message may go out. */
  const [turnChanges, setTurnChanges] = useState(0);
  const turnChanged = () => setTurnChanges(count => count + 1);
  // Tool output shown whole (the expand key) or folded.
  const [toolsExpanded, setToolsExpanded] = useState(false);
  const agentSetRef = useRef(false);
  const transcriptScrollRef = useRef<ScrollBoxHandle | null>(null);
  // Theme switch: with hermes-ink every render is a full cell-grid
  // frame, so changing useColors() context just re-renders the entire
  // tree with the new palette — no Static remount or nonce needed.
  const lastThemeRef = useRef<string>(currentTheme);
  // Cache of the last list_session_aliases response. The /channel
  // picker reads this to render "you'll overwrite X" hints in option
  // descriptions without firing a fresh round-trip. Default empty so
  // the picker degrades to "no overwrite info" if alias data hasn't
  // landed yet.
  const sessionAliasesRef = useRef<SessionAliasRow[]>([]);
  // True ⇔ the next session_aliases envelope should be echoed to the
  // system area. /aliases sets this; picker pre-fetches do not. This
  // splits "load cache" from "show user the list" so both can use the
  // same WS action without one path dumping output into the other.
  const sessionAliasesPrintRef = useRef<boolean>(false);
  useEffect(() => {
    if (lastThemeRef.current !== currentTheme) {
      lastThemeRef.current = currentTheme;
    }
  }, [currentTheme]);

  // 1Hz tick for elapsed-seconds display while a turn is active.
  useEffect(() => {
    if (!activity) return;
    const t = setInterval(() => setTick((x) => x + 1), 1000);
    return () => clearInterval(t);
  }, [activity]);

  useEffect(() => {
    for (const warning of keybindings.warnings) pushSystem(warning);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [keybindings]);

  // Pull the worker's unified command registry (skill / user / project /
  // plugin / mcp layers) so completion, ctrl+K, and /help include them. The
  // project layer is that of the conversation shown, which a new one has once
  // its first message is accepted.
  useEffect(() => {
    let stored = false;
    void loadBackendCommands(conversationId);
    return client.on((event) => {
      const type: string = event.type;
      const accepted = type === 'chat_ack' && !stored;
      stored ||= accepted;
      if (accepted || type === 'session_moved' || type === 'skills:changed') void loadBackendCommands(conversationId);
    });
  }, [client, conversationId]);

  const pushSystem = useCallback((text: string) => transcript.notice(text), [transcript]);
  useFolderNotice(client, conversationId, pushSystem);
  useEffect(
    () => (conversationId ? announceHiddenSecrets(client, conversationId, pushSystem) : undefined),
    [client, conversationId, pushSystem],
  );
  useEffect(() => { if (startsPrivate && !initialConversation) pushSystem(PRIVATE_STARTED()); }, []); // eslint-disable-line react-hooks/exhaustive-deps

  const startTurn = (verb: string) =>
    setActivity({ verb, startedAt: Date.now() });

  const [turn] = useState(() => new TurnLifecycle(turnChanged));
  const waiting = useWaitingMessages(client, conversationId, queue.expectedBranch(), {
    isSent: id => transcript.hasRequest(id),
    giveBack: (message, sessionId) => queue.giveBack([message], sessionId),
    say: pushSystem,
  });
  const waitingRows: QueuedMessage[] = waiting.shown.map(message => ({ id: message.id, text: message.text, attachments: [], waiting: message, compare: message.compare }));
  const leaveView = () => {
    retirePermission();
    viewScope.invalidate();
    setPickerKind(kind => kind === 'branch' || kind === 'project' || kind === 'harness' ? null : kind);
    setPanel(null);
  };
  const leaveSelection = () => {
    leaveView();
    sessionScope.invalidate();
  };
  const selectQueueBranch: typeof queue.selectBranch = (sid, branch, source) => {
    const previous = queue.expectedBranch(sid);
    queue.selectBranch(sid, branch, source);
    if (previous !== queue.expectedBranch(sid)) leaveView();
  };
  const setConversationId: React.Dispatch<React.SetStateAction<string | undefined>> = update => {
    const value = typeof update === 'function' ? update(selectedId.current) : update;
    if (value === selectedId.current) {
      if (value && !turn.pending) reads.reload();
      return;
    }
    reads.retire();
    const left = turn.unanswered;
    const ended = privateChat.owns(selectedId.current) ? selectedId.current : undefined;
    if (ended) {
      // Nothing of it is handed to another conversation, and it ends here.
      if (left) turn.finish();
      void privateChat.end(ended).then(outcome => pushSystem(outcome === 'deleted' ? tr('The private chat was deleted.', '私密对话已删除。') : outcome ? PRIVATE_ELSEWHERE() : PRIVATE_LEFT_OVER()));
    } else if (left && selectedId.current === unstoredRef.current) {
      // No list names this conversation unless the Worker has stored it, so
      // its queue may never be seen again.
      turn.finish();
      queue.giveBack([{ id: left.rowId, text: left.text, attachments: left.attachments }], null);
    } else {
      turn.reject('unconfirmed');
    }
    turn.detach();
    if (value) turn.waitForView();
    leaveSelection();
    selectedId.current = value;
    fastTouchedRef.current = false;
    setFastModeState(false);
    privateChat.setDraft(false);
    setActivity(null);
    lastRevertedTurnRef.current = null;
    transcript.leave();
    selectConversation(value);
  };
  const newConversation = () => {
    const unanswered = turn.unanswered && selectedId.current === unstoredRef.current && !privateChat.isPrivate;
    if (!conversationId && privateChat.isPrivate) {
      setQueued([]);
      privateChat.setDraft(false);
    }
    setConversationId(undefined);
    setConversationTitle(undefined);
    transcript.reset();
    if (unanswered) pushSystem(LEFT_UNANSWERED());
  };
  const controls: SessionPickerContext = {
    client, pushSystem, currentConversation: conversationId,
    branchId: queue.expectedBranch(),
    signal: sessionScope.signal,
    viewSignal: viewScope.signal,
    waitingForView: () => turn.waitingForView,
    isCurrent: () => selectedId.current === conversationId,
    startCheckout: () => {
      reads.retire();
      leaveView();
      queue.checkoutStarted();
      turn.checkoutStarted();
    },
    finishCheckout: (outcome, branch) => {
      if (!conversationId || client.getState() !== 'connected') return;
      if (outcome === 'refused' || outcome === 'unchanged') {
        turn.viewed();
        if (queue.expectedBranch() === undefined) reads.reload();
        return;
      }
      // The previous branch may keep running. Only a matching read of
      // the destination can release input, including after a lost reply.
      if (outcome === 'switched') {
        selectBranch(conversationId, branch);
        queue.selectBranch(conversationId, branch, 'checkout');
      }
      turn.reject('unconfirmed');
      turn.detach();
      transcript.leave();
      setActivity(null);
      reads.reload();
    },
  };
  const finishTurn = () => {
    if (turn.executionId && unstoredRef.current === selectedId.current) unstoredRef.current = undefined;
    turn.finish();
    turnChanged();
    setActivity(null);
  };

  const vimEnabled = useVimSetting(client);
  const { simple, hidePersonal, covered } = useInterfaceView(client);
  useCoveredText(covered);
  const {
    setPermissionMode, restorePermission, retirePermission, permissionForSubmit, assignSession: keepChosenPermission,
  } = usePermissionSetting(
    client, conversationId, permissionMode, setPermissionModeState, pushSystem,
    () => selectedId.current === conversationId && !turn.waitingForView ? queue.expectedBranch() : undefined,
  );
  useShownConversation(client, conversationId);
  const isElsewhere = (id: string) => {
    const machine = conversations.rows.find((row) => row.id === id)?.machine_id;
    return Boolean(machine && machine !== 'local');
  };
  const reads = useWsEvents({
    client,
    pushSystem, finishTurn, selectQueueBranch,
    identifyAdmittedBranch(sid, branch) {
      // An admission names the original turn, never the current selection
      // of another client. Only a branchless draft needs that identity.
      if (typeof branch !== 'string' || !branch || selectedId.current !== sid
        || turn.waitingForView || queue.expectedBranch(sid) !== null) return;
      selectBranch(sid, branch);
      selectQueueBranch(sid, branch, 'admission');
    },
    bellEnabled, conversationId, chosenChannel, chosenAccount,
    setConversationId, setActivity,
    setTokensByConv, setWindowByConv, setTokenStatsByConv,
    setStats, setModel, setAgent, setAgentsList,
    setSettingsRows, setJobsList, setSelectedJob,
    setChannelAccounts, setChannelForms, setConversations, listOpen: pickerKind === 'resume',
    setQrAscii, setQrStatus,
    setPickerKind, setChosenChannel, setChosenAccount,
    setConversationTitle,
    setConnState: next => {
      if (next === 'disconnected') leaveView();
      setConnState(next);
    },
    setThinkingEffort,
    setFastMode: (enabled) => {
      fastTouchedRef.current = false;
      setFastModeState(enabled);
    },
    pendingLoadNoticeRef,
    restorePermission,
    learnPrivate: id => {
      if (privateChat.learn(id)) pushSystem(tr('Private chat. It was started elsewhere, so leaving it here does not delete it. /delete does.', '私密对话。它是在其他位置开始的，在这里离开不会删除它；/delete 可删除。'));
    },
    setSearchResults, setContextSearchQuery, setSessionLiveByConv,
    setChannelActivityByConv,
    agentSetRef, sessionAliasesPrintRef, sessionAliasesRef,
    turn, transcript, isInline, inFlight: queue.inFlight,
    isDraft: id => id === unstoredRef.current,
    stored: id => { if (id === unstoredRef.current) unstoredRef.current = undefined; },
    isElsewhere,
  });

  // ``openprogram --resume <id>`` seeds the id through the launcher
  // environment; useWsEvents loads it once the connection is up, so the
  // transcript and the session's settings show before the user types.
  // Ctrl-C and Esc stop the branch's foreground operation on the first
  // press: a turn that streams or has been sent, else a /compact.
  const stopCurrent = () => {
    if (client.getState() !== 'connected') {
      if (turn.unanswered) {
        turn.reject('unconfirmed', MAY_HAVE_ARRIVED());
        return 'turn';
      }
      // A disconnected socket cannot own a chat. Take back only messages
      // not yet written, keeping held retries under their original keys.
      const unwritten = queuedRef.current.filter(row => !row.delivery);
      if (unwritten.length && !turn.busy) {
        queue.giveBack(unwritten);
        setQueued(rows => rows.filter(row => !!row.delivery));
        pushSystem(NOT_SENT());
        return 'turn';
      }
    }
    turn.stopAdmission();
    if (transcript.streaming || turn.busy) compare.stopOthers();
    return stopForeground({
      client,
      running: Boolean(transcript.streaming) || turn.busy,
      executionId: turn.executionId,
      expectedVersion: turn.version,
      pendingSend: turn.pending,
      sessionId: conversationId,
      operationId: compactionOperation(conversationId),
      state: turn.stop,
      pushSystem,
      newCommandId: randomLocalId,
    });
  };

  const leave = () => {
    if (privateChat.isPrivate) {
      typedTextRef.current = '';
      if (!privateChat.owns(conversationId)) { app.exit(); return; }
      pushSystem(tr('Deleting the private chat…', '正在删除私密对话…'));
      let timer: ReturnType<typeof setTimeout> | undefined;
      const limitReached = new Promise<boolean>(resolve => { timer = setTimeout(() => resolve(false), 5000); });
      void Promise.race([privateChat.endAll(), limitReached]).then(isDeleted => {
        // A timer that still runs would keep the program alive after it left the screen.
        clearTimeout(timer);
        if (!isDeleted) setExitNotice(PRIVATE_LEFT_OVER());
        app.exit();
      });
      return;
    }
    const send = turn.unanswered;
    const unsent = [...(send?.lost ? [send] : []), ...(queue.returned ?? []), ...queuedRef.current.filter(row => !queue.inFlight.has(row))];
    const from = queue.selected;
    const to = conversationId && conversationId === unstoredRef.current && (!send || send.lost)
      ? queue.newDraft : from;
    const typed = pickerKind ? getDraft(from) : typedTextRef.current;
    const text = [...unsent.map(row => row.text), typed, to !== from ? getDraft(to) : ''].filter(Boolean).join('\n\n');
    // The mounted editor also saves on unmount.
    typedTextRef.current = from === to ? text : '';
    if (to !== from) setDraft(from, '');
    setDraft(to, text);
    app.exit();
  };

  // Double-press Ctrl+C to exit (Claude Code / Hermes pattern).
  // First press: surface a "Press Ctrl+C again to exit" hint in
  // BottomBar and start an 800 ms timer. Second press inside the
  // window: app.exit(). Timer expires: clear the hint and reset.
  const [exitPending, setExitPending] = useState(false);
  const exitTimerRef = useRef<NodeJS.Timeout | null>(null);
  const lastCtrlCRef = useRef<number>(0);

  useEffect(() => () => {
    if (exitTimerRef.current) clearTimeout(exitTimerRef.current);
  }, []);

  useInput((input, key) => {
    // While a new shortcut is recorded every key is the recorder's.
    if (pickerKind === 'shortcut_record') return;
    if (key.ctrl && input === 'c') {
      const unanswered = client.getState() !== 'connected' || !!turn.unanswered;
      if (stopCurrent() && !unanswered) return;
      // Idle: double Ctrl-C exits the app (unchanged).
      const now = Date.now();
      const recent = now - lastCtrlCRef.current <= 800
        && exitTimerRef.current !== null;
      if (recent) {
        if (exitTimerRef.current) clearTimeout(exitTimerRef.current);
        exitTimerRef.current = null;
        setExitPending(false);
        leave();
        return;
      }
      lastCtrlCRef.current = now;
      setExitPending(true);
      if (exitTimerRef.current) clearTimeout(exitTimerRef.current);
      exitTimerRef.current = setTimeout(() => {
        exitTimerRef.current = null;
        setExitPending(false);
      }, 800);
      return;
    }
    // shift+tab cycles the permission tiers in the picker's order. Skipped
    // while a picker owns the input (multi-ask uses shift+tab to go back).
    if (bindingMatches(keybindings, 'app.permissionCycle', input, key) && !pickerKind) {
      setPermissionMode((m) => {
        const i = PERMISSION_MODES.indexOf(m);
        return i < 0 ? DEFAULT_PERMISSION_MODE : PERMISSION_MODES[(i + 1) % PERMISSION_MODES.length]!;
      });
      return;
    }
    // Ctrl+K — command palette over the slash registry (opencode's
    // command-palette). Only when nothing else is open / streaming.
    if (bindingMatches(keybindings, 'app.toolsExpand', input, key)) {
      setToolsExpanded((x) => !x);
      return;
    }
    if (bindingMatches(keybindings, 'app.commandPalette', input, key) && !pickerKind && !streaming) {
      setPickerKind('commands');
      return;
    }
    // Esc closes the channel_qr_wait picker (no input form to absorb
    // it). Other pickers handle their own onCancel via Picker/LineInput
    // — this is just for the read-only QR display.
    if (key.escape && pickerKind === 'channel_qr_wait') {
      pushSystem(tr('QR login cancelled.', '已取消扫码登录。'));
      setQrAscii(undefined);
      setQrStatus(undefined);
      setPickerKind(null);
      return;
    }
  });

  const setFastMode = useCallback((enabled: boolean) => {
    fastTouchedRef.current = true;
    setFastModeState(enabled);
    if (conversationId && conversationId !== unstoredRef.current && client.getState() === 'connected') {
      const branchId = queue.expectedBranch();
      void backendFetch(`${backendBase()}/api/sessions/${encodeURIComponent(conversationId)}/branch_settings`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          service_tier: enabled ? 'priority' : '',
          ...(branchId ? { branch_id: branchId } : {}),
        }),
      }).then(async (response) => {
        if (!response.ok) {
          const data = await response.json().catch(() => ({})) as { error?: string; message?: string };
          pushSystem(tr(
            `Fast mode was not saved: ${data.message ?? data.error ?? `HTTP ${response.status}`}`,
            `高速模式未保存：${data.message ?? data.error ?? `HTTP ${response.status}`}`,
          ));
        }
      }).catch(() => {
        /* local preference still rides the next turn's service_tier field */
      });
    }
  }, [client, conversationId, pushSystem, queue]);

  const openConversation = useCallback((id: string, notice?: string) => {
    if (id === selectedId.current) {
      if (notice) pushSystem(notice);
      return;
    }
    if (notice) pendingLoadNoticeRef.current = notice;
    setConversationId(id);
    transcript.reset();
    if (notice) pushSystem(notice);
  }, [pushSystem, setConversationId, transcript]);

  const pickModel = (provider: string, picked: string) => {
    client.send({ action: 'switch_model', provider, model: picked, session_id: conversationId });
  };
  const switchModel = (text: string) => {
    void readModels(modelChoice.harness, undefined, conversationId).then(rows => {
      if (selectedId.current !== conversationId) return;
      const named = namedModel(text, rows, modelChoice);
      if ('error' in named) pushSystem(named.error);
      else pickModel(named.provider, named.model);
    }).catch(error => pushSystem(tr(`The model was not changed: ${errorText(error)}`, `未更改模型：${errorText(error)}`)));
  };

  /** Every submitted line, message or command, goes to the up-arrow history.
   *  A token in a command is not written down. */
  const record = (text: string) => {
    if (privateChat.isPrivate || /\s--bearer\s/.test(text)) privateChat.remember(text);
    else setHistory((h) => {
      if (h[h.length - 1] === text) return h;
      appendHistory(text);
      return [...h, text].slice(-500);
    });
  };
  const onSubmit = (text: string, attachments: PendingAttachment[] = [], queuedRow?: QueuedMessage) => {
    if (!text.trim()) return;
    // The models chosen with /compare are for the next message typed.
    const several = queuedRow ? queuedRow.compare : compare.chosen ?? undefined;
    // An earlier message goes first.
    const isBehind = !queuedRow && queuedRef.current.some(row => !row.delivery);
    // The Worker keeps a message until the turn or /compact that runs has ended.
    const isBeside = turn.busy || (!!activity && !!conversationId);
    const sendChat = (chatText: string, placed: PendingAttachment[] = [], typed?: string, now = queuedRow?.now) => {
      const park = (parked: string, files: PendingAttachment[]) => {
        queue.park(parked, files, queuedRow, several, now);
        if (several && !queuedRow) compare.choose(null);
      };
      if (isBehind || selectedId.current !== conversationId || !queue.stillSelected()
        || client.getState() !== 'connected' || turn.waitingForView || turn.pending) {
        park(chatText, placed);
        return;
      }
      const expectedBranch = queue.expectedBranch();
      if (expectedBranch === undefined) {
        park(chatText, placed);
        pushSystem(tr('Message queued until the conversation’s branch loads.', '消息已排队，等待对话分支加载。'));
        return;
      }
      // `@path` to an image or PDF attaches it, like a pasted path.
      const retry = queuedRow ? queuedRow.retry : queue.takeEdit(chatText, placed);
      let shown = chatText;
      const files = [...placed];
      for (const { token, path } of retry ? [] : mentionedAttachmentPaths(chatText)) {
        const made = attachmentFromPath(path, nextAttachmentNumber(files));
        if ('error' in made) {
          pushSystem(made.error);
          continue;
        }
        files.push(made);
        shown = shown.replace(token, made.label);
      }
      const outgoing = buildOutgoing(shown, files);
      const rowId = `u-${randomLocalId()}`;
      if (!isBeside && !conversationTitle && committed.length === 0) {
        // Mirror server-side behaviour: first user message becomes the title.
        setConversationTitle(chatText.slice(0, 50) + (chatText.length > 50 ? '…' : ''));
      }
      if (!isBeside) startTurn('Thinking');
      // A new conversation gets its id here, as a Web draft does, so the
      // first turn can be stopped by its send before the ack names it.
      const sessionId = conversationId ?? `local_${randomLocalId()}`;
      if (!conversationId) {
        unstoredRef.current = sessionId;
        if (privateChat.isPrivate) privateChat.assign(sessionId);
        queue.assignSession(sessionId);
        keepChosenPermission(sessionId);
        leaveSelection();
        selectedId.current = sessionId;
        selectConversation(sessionId);
      }
      const requestId = retry?.client_request_id ?? `${randomLocalId()}${randomLocalId()}`;
      const frame: ChatCommand = retry ?? {
        action: 'chat',
        session_id: sessionId,
        client_request_id: requestId,
        agent_id: agent,
        expected_branch_id: expectedBranch,
        wait: true,
        ...(now ? { now } : {}),
        text: outgoing.text,
        attachments: outgoing.attachments.length ? outgoing.attachments : undefined,
        thinking_effort: thinkingEffort,
        ...(fastMode && modelChoice.fastSupported !== false
          ? { service_tier: 'priority' }
          : fastTouchedRef.current ? { service_tier: '' } : {}),
        permission_mode: permissionForSubmit(sessionId),
        ...(privateChat.owns(sessionId) ? { private: true } : {}),
        ...(several ? { compare: several } : {}),
        ...(nextRecording.current ? { recording: nextRecording.current.id } : {}),
      };
      const drawn = !retry && nextRecording.current ? `${shown}\n${recordingLabel(nextRecording.current.steps)}` : shown;
      if (!retry) nextRecording.current = null;
      if (frame.compare) compare.sentAs(requestId);
      const unreadFiles = several ? filesNote(several.tools ?? 'none', '', files.filter(({ kind }) => kind !== 'image').length, tr) : null;
      if (unreadFiles) pushSystem(unreadFiles);
      if (isBeside) {
        const row = { ...(queuedRow ?? enqueue([], shown)[0]!), text: shown, attachments: files, command: typed, compare: frame.compare };
        const request_id = `${randomLocalId()}${randomLocalId()}`;
        queue.inFlight.write(row, frame, request_id, () => client.sendNow({ ...frame, request_id, history_version: 3 }));
        return;
      }
      transcript.sent(rowId, requestId, drawn);
      const message: SentMessage = {
        frame, text: typed ?? shown, attachments: files, rowId, attempts: 1, resent: !!retry,
        lost: false, waitingSince: Date.now(),
      };
      const recover = queue.recover(frame, message.text, files);
      reads.cancelRefresh();
      turn.submit({ sessionId, requestId }, request_id => client.sendNow({ ...frame, request_id, history_version: 3 }), (issue, reason) => {
        transcript.withdraw(rowId);
        if (reason && selectedId.current === sessionId && queue.expectedBranch(sessionId) === expectedBranch) {
          queue.giveBack([{
            id: requestId, text: message.text, attachments: files,
            retry: issue === 'unconfirmed' ? frame : undefined, compare: frame.compare,
          }], sessionId);
          pushSystem(reason);
        } else recover(issue);
        setActivity(null);
        transcript.close();
      }, message);
    };
    // Expansion, command registration and local files may have changed
    // since an unconfirmed send. Its frozen frame is the only safe retry.
    if (queuedRow?.command || queuedRow?.retry || queuedRow?.now || (!queuedRow && queue.editedRetry(text, attachments))) {
      sendChat(text, attachments, queuedRow?.command);
      return;
    }
    // A row was written down when it was typed.
    if (!queuedRow) record(text);
    // The Worker strips leading spaces before resolving a command. Apply
    // Ink’s explicit Goal start rule to the same inputs.
    if (text.startsWith('/') || /^\s+\/goal(?:\s|$)/i.test(text)) {
      if (text.trim().startsWith('/search')) setSearchBaseDraft('');
      // Open the in-TUI account manager for a provider: prefetch the list so the
      // panel paints populated; open it even if the fetch fails (Add still works
      // and triggers auto-install for claude-code).
      const openAccountsPanel = (providerId: string) => {
        setAccountsProviderId(providerId);
        void makeCredentialsClient(providerId).fetch()
          .then((s) => setAccountsState(s))
          .catch(() => { /* paint empty; Add will install + refresh */ })
          .finally(() => {
            setAccountSelected(null);
            setAccountPendingAdd(null);
            setAccountLogin(null);
            setPickerKind('acct_list');
          });
      };
      if (privateChat.isPrivate && /^\/(rename|export|e)(\s|$)/i.test(text)) {
        pushSystem(/^\/rename/i.test(text) ? tr('A private chat has no title to change.', '私密对话没有可更改的标题。') : tr('A private chat is not exported. /copy copies the last reply.', '私密对话不能导出。/copy 可复制最近一条回复。'));
        return;
      }
      const isWork = handleWorkSlash(text, {
        client, pushSystem, currentConversation: conversationId,
        busy: Boolean(activity) || turn.busy,
        openPanel: next => { if (selectedId.current === conversationId) setPanel(next); },
        askSideQuestion: question => !!conversationId && sideQuestions.ask(conversationId, question),
        stopComparing: () => { compare.choose(null); return !!compare.chosen; },
        startPrivateChat: () => {
          newConversation();
          privateChat.setDraft(true);
          pushSystem(PRIVATE_STARTED());
        },
        limit,
        lastFileTurn: (direction) => transcript.lastFileTurn(direction),
        lastRevertedTurnId: () => lastRevertedTurnRef.current,
        rememberRevertedTurn: (msgId) => { lastRevertedTurnRef.current = msgId; },
        reloadConversation,
        checkoutBranch: (headMsgId) => applySessionChoice(controls, 'branch', headMsgId),
      });
      if (isWork) return;
      const handledDomain = handleDomainSlash(text, {
        ...controls,
        openPicker: kind => {
          pickerScope.current = controls;
          setPickerKind(kind);
        },
        setBranchesList,
        submitGoal: (command, startsTurn) => {
          if (startsTurn) {
            sendChat(command, attachments);
            return;
          }
          if (!conversationId || selectedId.current !== conversationId || !queue.stillSelected()
            || queue.expectedBranch() === undefined || turn.waitingForView || client.getState() !== 'connected') {
            pushSystem(tr('Goal command not sent. Wait for this conversation to load and try again.', '目标命令未发送。请等待此对话加载后重试。'));
            return;
          }
          turn.submitControl(conversationId, id => client.sendNow({
            action: 'chat', session_id: conversationId, expected_branch_id: queue.expectedBranch(),
            text: command, client_request_id: id, request_id: id,
          }), pushSystem);
        },
        setConversationTitle,
        resetConversation: () => { privateChat.disown(conversationId); newConversation(); },
        setHarnessesList,
        setProjectsList,
      });
      if (handledDomain) return;
      const handled = handleSlash(text, {
        client,
        pushSystem,
        clearCommitted: () => transcript.clear(),
        newSession: newConversation,
        exit: leave,
        openPicker: (kind) => setPickerKind(kind),
        openProviderAccounts: openAccountsPanel,
        openClaudeAccounts: () => openAccountsPanel('claude-code'),
        currentThinkingEffort: thinkingEffort,
        availableThinkingEfforts: modelChoice.thinkingLevels,
        setThinkingEffort,
        fastMode: fastMode && modelChoice.fastSupported !== false,
        fastCapability: modelChoice.fastCapability,
        fastSupported: modelChoice.fastSupported,
        setFastMode,
        currentPermissionMode: permissionMode,
        switchModel,
        setPermissionMode,
        toggleBell: () => {
          let next = bellEnabled;
          setBellEnabled((b) => {
            next = !b;
            return next;
          });
          return next;
        },
        showWelcome: () => {
          if (!stats) {
            pushSystem(tr('Stats not loaded yet — try again in a moment.', '统计信息尚未加载，请稍后重试。'));
            return;
          }
          const lines = [
            `OpenProgram · ${stats.agent?.name ?? '—'} · ${stats.agent?.model ?? '—'}`,
            tr(`${stats.programs_count ?? 0} programs · ${stats.skills_count ?? 0} skills · ${stats.agents_count ?? 0} agents · ${stats.conversations_count ?? 0} sessions`, `${stats.programs_count ?? 0} 个程序 · ${stats.skills_count ?? 0} 个技能 · ${stats.agents_count ?? 0} 个 Agent · ${stats.conversations_count ?? 0} 个对话`),
          ];
          if (stats.top_programs?.length) {
            lines.push(`${tr('programs:', '程序：')} ${stats.top_programs.map((p) => p.name).filter(Boolean).join(' · ')}`);
          }
          if (stats.top_skills?.length) {
            lines.push(`${tr('skills:', '技能：')} ${stats.top_skills.map((s) => s.name).filter(Boolean).join(' · ')}`);
          }
          pushSystem(lines.join('\n'));
        },
        showAgentInfo: () => {
          const a = agentsList.find((x) => x.id === agent);
          if (!a) {
            pushSystem(tr('No active agent.', '没有活动的 Agent。'));
            return;
          }
          const lines = [
            `${tr('agent:', 'Agent：')} ${a.name ?? a.id}  (${a.id})`,
            `${tr('model:', '模型：')} ${renderModel(a.model) ?? '—'}`,
            `${tr('default:', '默认：')} ${a.default ? tr('yes', '是') : tr('no', '否')}`,
          ];
          pushSystem(lines.join('\n'));
        },
        lastAssistantText: () => {
          for (let i = committed.length - 1; i >= 0; i--) {
            if (committed[i]?.role === 'assistant') return committed[i]!.text;
          }
          return null;
        },
        copyToClipboard: copyToClipboard,
        exportTranscript: async (filename) => {
          const format = /(?:^|\.)(html|pdf)$/i.exec(filename ?? '')?.[1]?.toLowerCase() as 'html' | 'pdf' | undefined;
          if (format) {
            if (!conversationId) throw new Error(tr('there is nothing to export yet', '还没有可导出的内容'));
            const name = filename!.includes('.') ? filename! : `openprogram-${Date.now()}.${format}`;
            return exportRendered(conversationId, format, exportTarget(name));
          }
          const fname = filename ?? `openprogram-${Date.now()}.md`;
          const path = exportTarget(fname);
          // Turns that were not scrolled to are read first.
          while (transcript.before) {
            if (!await reads.older() || selectedId.current !== conversationId) throw new Error(tr('the older messages could not be read', '未能读取更早的消息'));
          }
          const lines: string[] = [
            tr(`# OpenProgram session ${conversationId ?? '(unsaved)'}`, `# OpenProgram 对话 ${conversationId ?? '(unsaved)'}`),
            `agent: ${agent ?? '—'}`,
            `model: ${model ?? '—'}`,
            '',
          ];
          for (const t of transcript.drawn.committed) {
            lines.push(`## ${t.role}`);
            lines.push('');
            lines.push(t.text);
            lines.push('');
            for (const tc of t.tools ?? []) {
              lines.push(tr(`- tool: \`${tc.tool}\` ${tc.input ? `· ${tc.input}` : ''}`, `- 工具：\`${tc.tool}\` ${tc.input ? `· ${tc.input}` : ''}`));
            }
            if ((t.tools ?? []).length) lines.push('');
          }
          writeFileSync(path, lines.join('\n'));
          return path;
        },
        currentAgent: agent,
        currentModel: model,
        currentConversation: conversationId,
        currentBranchId: queue.expectedBranch(),
        openConversation,
        submitExecutionCommand: (...[operation, payload]) => {
          const executionId = turn.executionId;
          const expectedVersion = turn.version;
          if (!executionId || typeof expectedVersion !== 'number') return false;
          const target: Omit<ForkCommand, 'action' | 'payload'> = {
            type: 'execution.command',
            command_id: randomLocalId(),
            execution_id: executionId,
            expected_version: expectedVersion,
          };
          if (operation === 'fork') client.send({ ...target, action: 'execution.fork', payload });
          else client.send({ ...target, action: 'execution.retry', payload });
          return true;
        },
        setTheme: (name: string) => {
          if (!isThemeSetting(name)) return false;
          setThemeSetting(name);
          return true;
        },
        requestAliasesPrint: () => { sessionAliasesPrintRef.current = true; },
        submitChat: sendChat,
        steer: message => sendChat(message, attachments, undefined, true),
      });
      if (handled) return;
      // Not a TUI-local action — try the worker's unified command
      // registry (skill / user / project / plugin / mcp layers). The
      // rendered body becomes this turn's message, mirroring the web
      // composer's expansion semantics.
      const head = text.trim().split(/\s+/)[0]!.slice(1);
      if (findBackendCommand(head)) {
        if (isBehind) {
          queue.park(text, attachments);
          return;
        }
        const complete = queue.renderCommand(text, attachments, queuedRow);
        void invokeBackendCommand(text, conversationId).then((res) => {
          if (res?.ok && res.kind === 'prompt' && typeof res.rendered === 'string' && res.rendered.trim()) {
            complete(res.rendered);
          } else if (res?.ok && res.kind === 'local') {
            complete(text);
          } else {
            complete();
            if (selectedId.current === conversationId && queue.stillSelected()) {
              pushSystem(res?.error || tr(`/${head}: command failed to render.`, `/${head}：命令处理失败。`));
            }
          }
        });
        return;
      }
    }
    sendChat(text, attachments);
  };

  // The oldest message the Worker does not have goes out, one at a time: the order is that of the answers.
  useEffect(() => {
    const row = queuedRef.current.find(item => !item.delivery);
    if (!row || row.rendering || queue.inFlight.has(row) || turn.pending || turn.waitingForView
      || connState !== 'connected' || queue.expectedBranch() === undefined) return;
    if (row.isLost && !(client.hasCapability(REPEAT_SEND) && !isElsewhere(conversationId!))) {
      // The Worker may have it, and would not recognise it.
      setQueued(rows => rows.map(item => (item === row ? { ...row, isLost: undefined, delivery: 'unconfirmed' } : item)));
      return;
    }
    if ((activity || turn.busy) && !row.command && !row.retry && waitsForTurn(row.text)) return;
    if (row.after && row.after === (turn.executionId ?? (activity ? 'operation' : undefined))) return;
    setQueued(rows => rows.filter(item => item !== row));
    onSubmit(row.text, row.attachments, row);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activity, queued, connState, turn.waitingForView, conversationId, turnChanges]);

  const onCancel = () => { stopCurrent(); };

  const elapsed = activity ? (Date.now() - activity.startedAt) / 1000 : undefined;
  void tick; // depend on tick so elapsed re-renders every second
  const streamRate = (() => {
    if (!activity?.streamStartedAt || !activity.streamedChars) return undefined;
    const dt = (Date.now() - activity.streamStartedAt) / 1000;
    if (dt <= 0.1) return undefined;
    return Math.round(activity.streamedChars / dt);
  })();
  const sessionStatus = !conversationId
    ? 'empty'
    : sessionLiveByConv[conversationId]
    ? 'active'
    : 'loaded';

  // Picker switch lives in pickerRouter.tsx — every legacy
  // picker (model / agent / channel chain / theme / resume / etc.)
  // wires the same set of REPL setters and the WS client, so we
  // bundle them through a single ctx object.
  const pickerNode = buildPickerNode({
    controls: pickerScope.current ?? controls,
    client, colors, pushSystem,
    pickerKind, pendingAttach, questions,
    chosenChannel, chosenAccount, conversationId,
    modelChoice, pickModel, agentsList, harnessesList, projectsList, channelAccounts, channelForms, branchesList,
    settingsRows, jobsList, selectedJob,
    registerForm, qrAscii, qrStatus, conversations,
    contextSearchQuery, searchResults, searchBaseDraft,
    thinkingEffort, permissionMode,
    accountsProviderId, accountsState, accountSelected, accountPendingAdd, accountLogin,
    setPickerKind, setPendingAttach,
    setChosenChannel, setChosenAccount, setConversationId, setAgent,
    setQrAscii, setQrStatus, clearTranscript: () => transcript.reset(), setRegisterForm,
    setContextSearchQuery, setSearchResults, setPromptDraft,
    setThinkingEffort, setPermissionMode, setSelectedJob,
    setAccountsProviderId, setAccountsState, setAccountSelected,
    setAccountPendingAdd, setAccountLogin,
    onSubmit,
    sessionAliasesRef,
    keybindings,
    recordingAction,
    setRecordingAction,
  });

  // A panel that ends late, after an import, leaves the one opened since alone.
  const closePanel = () => setPanel(open => (open === panel ? null : open));
  const reloadConversation = (notice?: string) => {
    // An answer can come after another conversation was opened.
    if (selectedId.current !== conversationId) return;
    transcript.leave();
    reads.reload(notice);
  };
  const panelNode = panel?.kind === 'side_question' ? (
    <SideQuestionPanel
      asked={sideQuestions.of(conversationId)}
      initialDraft={conversationId && sideQuestions.draft(conversationId)}
      onDraft={text => { if (conversationId) sideQuestions.keepDraft(conversationId, text); }}
      onClear={() => { if (conversationId) sideQuestions.clear(conversationId); }}
      onAsk={question => !!conversationId && sideQuestions.ask(conversationId, question)}
      onStop={() => { if (conversationId) sideQuestions.stop(conversationId); }}
      onAskAgain={() => { if (conversationId) sideQuestions.askAgain(conversationId); }}
      onCopy={answer => { void copyToClipboard(answer).then(ok => pushSystem(ok ? tr('Copied the answer to the side question.', '已复制附带问题的回答。') : tr('The clipboard is not available.', '剪贴板不可用。'))); }}
      onClose={closePanel}
    />
  ) : panel ? (
    <PanelHost
      panel={panel} client={client} sessionId={conversationId} say={pushSystem} close={closePanel} write={setPromptDraft}
      giveBack={message => queue.giveBack([{ id: randomLocalId(), ...message }])}
      reload={reloadConversation}
      checkoutBranch={headMsgId => applySessionChoice(controls, 'branch', headMsgId)}
      sendRecording={recording => { nextRecording.current = recording; }}
      open={id => { setConversationId(id); if (conversationId !== id) transcript.reset(); setPanel(null); }}
      compare={{
        chosen: compare.chosen, choose: compare.choose,
        onTaken: (notice, effort) => {
          // Every message carries the terminal's effort: it is the reply's from here on.
          const own = THINKING_EFFORTS.find(level => level === effort);
          if (own) setThinkingEffort(own);
          reloadConversation(notice);
        },
      }}
    />
  ) : null;

  return (
    <KeybindingsProvider bindings={keybindings}>
    <SimpleViewContext.Provider value={simple}>
    <ToolExpansionContext.Provider value={toolsExpanded}>
    <Shell mouseTracking={altScreen && !screenReader} mode={altScreen && !screenReader ? 'alt' : 'inline'}>
      <TranscriptViewport
        stickyBottom
        scrollRef={transcriptScrollRef}
        readOlder={!isInline && transcript.before ? () => void reads.older() : undefined}
        olderPages={transcript.olderPages}
      >
        <Messages
          committed={committed}
          streaming={streaming}
          welcome={pickerNode || panelNode ? undefined : (stats ?? {})}
          fillWelcome={committed.length === 0 && !streaming && !pickerNode && !panelNode}
        />
      </TranscriptViewport>
      {activity ? (
        <Spinner
          verb={activityText(activity.verb)}
          detail={
            streamRate !== undefined
              ? tr(`${streamRate} chars/s${activity.detail ? ` · ${activity.detail}` : ''}`, `${streamRate} 字符/秒${activity.detail ? ` · ${activity.detail}` : ''}`)
              : activity.detail && activityText(activity.detail)
          }
          elapsed={elapsed}
        />
      ) : null}
      {/* New-kit modals win over the legacy pickerKind switch. As
          screens migrate to ModalProvider.push(), they show here.
          Legacy pickerNode (channel / resume / etc.) renders below
          when no modal is open and no kit modal is mounted. */}
      <ModalHost />
      {/* Toasts overlay any open modal — shown above PromptInput so
          they don't get clipped by the bottom-anchored chrome. */}
      <ToastHost />
      <GoalStatus client={client} sessionId={conversationId} />
      <ResearchStatus client={client} sessionId={conversationId} />
      {limit.line ? <StatusLine text={limit.line} /> : null}
      {lowDisk ? <StatusLine text={lowDisk} /> : null}
      {accessWait ? <StatusLine text={accessWait} /> : null}
      {compare.chosen ? <StatusLine text={choiceLine(compare.chosen)} /> : null}
      {pickerNode ?? panelNode ?? (
        <PromptInput
          key={queue.selected}
          onSubmit={(text, files = []) => {
            if (!(activity || turn.busy) || !waitsForTurn(text)) return onSubmit(text, files);
            record(text);
            queue.park(text, files);
          }}
          busy={!!activity}
          onCancel={onCancel}
          queued={[...waitingRows, ...queued]}
          onTakeQueued={(index) => {
            const waits = waitingRows[index]?.waiting;
            if (waits) { void waiting.withdraw(waits, true); return undefined; }
            const [row, rest] = takeAt(queuedRef.current, index - waitingRows.length);
            // It is on its way: a moment later it is the Worker's row, or it is back.
            if (!row || queue.inFlight.has(row)) return undefined;
            queue.edit(row);
            if (row.compare) compare.choose({ tools: 'none', ...row.compare });
            setQueued(rest);
            return row;
          }}
          onRemoveQueued={(index) => {
            const waits = waitingRows[index]?.waiting;
            if (waits) void waiting.withdraw(waits, false);
            else setQueued(rows => (rows[index - waitingRows.length] && !queue.inFlight.has(rows[index - waitingRows.length]!)
              ? removeAt(rows, index - waitingRows.length) : rows));
          }}
          onAttachError={pushSystem}
          history={privateChat.isPrivate ? [...history, ...privateChat.history] : history}
          initialDraft={promptDraft}
          onDraftApplied={() => setPromptDraft(undefined)}
          typedText={typedTextRef}
          returned={queue.returned}
          onReturnedApplied={() => {
            const several = queue.returned?.find(row => row.compare)?.compare;
            if (several) compare.choose({ tools: 'none', ...several });
            queue.clearReturned();
          }}
          draftKey={queue.selected}
          drafts={queue.drafts}
          conversationId={conversationId}
          onContextSearch={(draft) => {
            setSearchBaseDraft(draft);
            setContextSearchQuery('');
            setSearchResults([]);
            setPickerKind('context_search');
          }}
          onShowShortcuts={() => setPickerKind('shortcuts')}
          vim={vimEnabled}
        />
      )}
      <ChannelActivityFeed
        activities={channelActivityByConv}
        currentConvId={conversationId}
      />
      <BottomBar
          agent={agent}
          model={isAuto(modelChoice.provider) ? 'Auto' : model}
          isPrivate={privateChat.isPrivate}
          hidesPersonal={hidePersonal}
          runningCount={runningCount}
          conversationId={conversationId}
          conversationTitle={conversationTitle}
          busy={!!activity}
          tokens={conversationId ? tokensByConv[conversationId] : undefined}
          permissionMode={permissionMode}
          thinkingEffort={thinkingEffort}
          fastMode={fastMode && modelChoice.fastSupported !== false}
          connState={connState}
          sessionStatus={sessionStatus}
          contextWindow={conversationId ? windowByConv[conversationId] : undefined}
          cacheHitRate={conversationId ? tokenStatsByConv[conversationId]?.cache_hit_rate : undefined}
          cacheReadTotal={conversationId ? tokenStatsByConv[conversationId]?.cache_read_total : undefined}
          tokenSourceMix={conversationId ? tokenStatsByConv[conversationId]?.source_mix : undefined}
          exitPending={exitPending}
        />
    </Shell>
    </ToolExpansionContext.Provider>
    </SimpleViewContext.Provider>
    </KeybindingsProvider>
  );
};
