import { usePermissionSetting } from './repl/usePermissionSetting.js';
import { useVimSetting } from '../utils/vimSetting.js';
import React, { useEffect, useState, useRef } from 'react';
import { watch, writeFileSync } from 'fs';
import { basename, dirname } from 'path';
import { Box, Text, useApp, useInput } from '../runtime/index';
import type { ScrollBoxHandle } from '../runtime/index';
import { Shell, ModalHost, ToastHost } from '../ui/index.js';
import { StatsEnvelope, ConnectionState } from '../ws/client.js';
import { BottomBar } from '../components/BottomBar.js';
import { GoalStatus } from '../components/GoalStatus.js';
import { Messages } from '../components/Messages.js';
import { Spinner } from '../components/Spinner.js';
import { Turn } from '../components/Turn.js';
import { TranscriptViewport } from '../components/TranscriptViewport.js';
import { PromptInput } from '../components/PromptInput/PromptInput.js';
import { handleSlash } from '../commands/handler.js';
import { handleDomainSlash, isUrgentSlashCommand } from '../commands/domainCommands.js';
import {
  loadBackendCommands,
  findBackendCommand,
  invokeBackendCommand,
} from '../commands/registry.js';
import { loadHistory, appendHistory } from '../utils/history.js';
import { copyToClipboard } from '../utils/clipboard.js';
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
  PendingDecision,
  PendingAttach,
  ProjectRow,
  SessionAliasRow,
  ChannelAccountRow,
  PastConversation,
  RegisterForm,
  SearchResultRow,
  ThinkingEffort,
  PermissionMode,
} from './repl/types.js';
import { PERMISSION_MODES } from './repl/types.js';
import { ChannelActivityFeed } from '../components/ChannelActivityFeed.js';
import type { SettingRow } from '../components/SettingsPanel.js';
import type { JobRow } from '../ws/client.js';
import { randomLocalId, renderModel } from './repl/helpers.js';
import { stopForeground, type PendingSend, type StopState } from './repl/cancelExecution.js';
import { compactionOperation } from './repl/wsHandlers/handleChatResponse.js';
import { buildPickerNode } from './repl/pickerRouter.js';
import { useWsEvents } from './repl/useWsEvents.js';
import { makeCredentialsClient } from '../utils/providerAccounts.js';
import { KeybindingsProvider } from '../keybindings/KeybindingsContext.js';
import { bindingMatches, keybindingsPath, loadBindings } from '../keybindings/resolve.js';
import { ToolExpansionContext } from '../components/tools/ToolRow.js';
import { enqueue, nextToSend, removeAt, takeAt, type QueuedMessage } from '../utils/messageQueue.js';
import {
  attachmentFromPath,
  buildOutgoing,
  mentionedAttachmentPaths,
  nextAttachmentNumber,
  type PendingAttachment,
} from '../utils/attachments.js';
import { EMPTY_CREDENTIALS, type CredentialList, type AddStarted } from '../utils/providerAccounts.js';

export type { REPLProps } from './repl/types.js';

export const REPL: React.FC<REPLProps> = ({
  client,
  initialAgent,
  initialConversation,
  altScreen = true,
  screenReader = false,
}) => {
  const app = useApp();
  const [committed, setCommitted] = useState<Turn[]>([]);
  const [streaming, setStreaming] = useState<Turn | null>(null);
  const [agent, setAgent] = useState<string | undefined>(initialAgent);
  const [model, setModel] = useState<string | undefined>(undefined);
  const [conversationId, setConversationId] = useState<string | undefined>(initialConversation);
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
  const [modelsList, setModelsList] = useState<string[]>([]);
  const [settingsRows, setSettingsRows] = useState<SettingRow[]>([]);
  const [jobsList, setJobsList] = useState<JobRow[]>([]);
  const [selectedJob, setSelectedJob] = useState<JobRow | null>(null);
  const [branchesList, setBranchesList] = useState<BranchRow[]>([]);
  const [pastConversations, setPastConversations] = useState<
    Array<{
      id?: string;
      title?: string;
      created_at?: number;
      /** Channel name for channel-bound sessions ("wechat", "telegram", …). */
      source?: string;
      /** Display name for the bound peer (e.g. WeChat nickname). */
      peer_display?: string;
    }>
  >([]);
  const [pickerKind, setPickerKind] = useState<PickerKind>(null);
  // FIFO queue of system "needs a decision" requests (runtime.ask /
  // confirm / approval). The head occupies the input slot as the
  // `question` picker; answering pops it and the next surfaces. Mirrors
  // the web composer's pendingDecisions. Driven by useWsEvents.
  const [pendingDecisions, setPendingDecisions] = useState<PendingDecision[]>([]);
  const [pendingAttach, setPendingAttach] = useState<PendingAttach | null>(null);
  const [registerForm, setRegisterForm] = useState<{
    channel?: string;
    accountId?: string;
  }>({});
  const { setThemeSetting, currentTheme, colors } = useTheme();
  const [channelAccounts, setChannelAccounts] = useState<
    Array<{ channel?: string; account_id?: string; configured?: boolean }>
  >([]);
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
  // menu. Starts at the default, Bypass; a resumed session restores
  // its saved tier via session_loaded.
  const [permissionMode, setPermissionModeState] = useState<PermissionMode>('bypass');
  // Thinking effort cycle: off → minimal → low → medium → high → xhigh → off.
  const [thinkingEffort, setThinkingEffort] = useState<ThinkingEffort>('xhigh');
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
  // Messages typed while the turn runs; sent one per turn when it ends.
  const [queued, setQueued] = useState<QueuedMessage[]>([]);
  const queuedRef = useRef(queued);
  queuedRef.current = queued;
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
  // plugin / mcp layers) so completion, ctrl+K, and /help include them.
  useEffect(() => {
    void loadBackendCommands();
  }, []);

  useEffect(() => {
    return client.on((ev) => {
      if (ev.type === 'projects_list' && Array.isArray(ev.data.projects)) {
        setProjectsList(ev.data.projects as ProjectRow[]);
      }
    });
  }, [client]);

  const pushSystem = (text: string) =>
    setCommitted((m) => [
      ...m,
      { id: `s-${Date.now()}-${m.length}`, role: 'system', text },
    ]);

  const startTurn = (verb: string) =>
    setActivity({ verb, startedAt: Date.now() });

  const executionIdRef = useRef<string | undefined>(undefined);
  const executionVersionRef = useRef<number | undefined>(undefined);
  // The send the current turn started from: a stop names it until the ack
  // names the execution.
  const pendingSendRef = useRef<PendingSend | null>(null);
  // The stop of the turn in progress: every press sends it again with the
  // same command id; the next turn starts a new one.
  const stopRef = useRef<StopState>({ commandId: null });

  const finishTurn = () => {
    setActivity(null);
    stopRef.current = { commandId: null };
    executionIdRef.current = undefined;
    executionVersionRef.current = undefined;
    pendingSendRef.current = null;
  };


  const vimEnabled = useVimSetting(client);
  const { setPermissionMode, permissionForSubmit } = usePermissionSetting(
    client, conversationId, permissionMode, setPermissionModeState, pushSystem,
  );
  useWsEvents({
    client,
    pushSystem, finishTurn,
    bellEnabled, conversationId, chosenChannel, chosenAccount,
    setConversationId, setStreaming, setActivity, setCommitted,
    setTokensByConv, setWindowByConv, setTokenStatsByConv,
    setStats, setModel, setAgent, setAgentsList, setModelsList, setBranchesList,
    setSettingsRows, setJobsList, setSelectedJob,
    setChannelAccounts, setPastConversations,
    setQrAscii, setQrStatus,
    setPickerKind, setPendingDecisions, setChosenChannel, setChosenAccount,
    setConversationTitle, setConnState,
    setThinkingEffort, setPermissionMode: setPermissionModeState,
    setSearchResults, setContextSearchQuery, setSessionLiveByConv,
    setChannelActivityByConv,
    agentSetRef, sessionAliasesPrintRef, sessionAliasesRef,
    executionIdRef,
    executionVersionRef,
  });

  // ``openprogram --resume <id>`` seeds the id through the launcher
  // environment. Setting local state alone only makes subsequent messages use
  // that id; explicitly load it so the existing transcript and per-session
  // tools/effort/permission settings are visible before the user types.
  useEffect(() => {
    if (initialConversation) {
      client.send({ action: 'load_session', session_id: initialConversation });
    }
  }, [client, initialConversation]);
  // Ctrl-C and Esc stop the branch's foreground operation on the first
  // press: a turn that streams or has been sent, else a /compact.
  const stopCurrent = () => stopForeground({
    client,
    running: Boolean(streaming) || pendingSendRef.current !== null,
    executionId: executionIdRef.current || streaming?.executionId,
    expectedVersion: executionVersionRef.current,
    pendingSend: pendingSendRef.current,
    sessionId: conversationId,
    operationId: compactionOperation(conversationId),
    state: stopRef.current,
    pushSystem,
    newCommandId: randomLocalId,
  });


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
      // Running: the first press stops it (Claude Code, Codex).
      if (stopCurrent()) return;
      // Idle: double Ctrl-C exits the app (unchanged).
      const now = Date.now();
      const recent = now - lastCtrlCRef.current <= 800
        && exitTimerRef.current !== null;
      if (recent) {
        if (exitTimerRef.current) clearTimeout(exitTimerRef.current);
        exitTimerRef.current = null;
        setExitPending(false);
        app.exit();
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
        return i < 0 ? 'bypass' : PERMISSION_MODES[(i + 1) % PERMISSION_MODES.length]!;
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
      pushSystem('QR login cancelled.');
      setQrAscii(undefined);
      setQrStatus(undefined);
      setPickerKind(null);
      return;
    }
  });

  const onSubmit = (text: string, attachments: PendingAttachment[] = []) => {
    if (!text.trim()) return;
    const sendChat = (chatText: string, placed: PendingAttachment[] = []) => {
      // `@path` to an image or PDF attaches it, like a pasted path.
      let shown = chatText;
      const files = [...placed];
      for (const { token, path } of mentionedAttachmentPaths(chatText)) {
        const made = attachmentFromPath(path, nextAttachmentNumber(files));
        if ('error' in made) {
          pushSystem(made.error);
          continue;
        }
        files.push(made);
        shown = shown.replace(token, made.label);
      }
      const outgoing = buildOutgoing(shown, files);
      setCommitted((m) => [...m, { id: `u-${Date.now()}`, role: 'user', text: shown }]);
      if (!conversationTitle && committed.length === 0) {
        // Mirror server-side behaviour: first user message becomes the title.
        setConversationTitle(chatText.slice(0, 50) + (chatText.length > 50 ? '…' : ''));
      }
      startTurn('Thinking');
      // A new conversation gets its id here, as a Web draft does, so the
      // first turn can be stopped by its send before the ack names it.
      const sessionId = conversationId ?? `local_${randomLocalId()}`;
      if (!conversationId) setConversationId(sessionId);
      const requestId = `${randomLocalId()}${randomLocalId()}`;
      pendingSendRef.current = { sessionId, requestId };
      client.send({
        action: 'chat',
        session_id: sessionId,
        client_request_id: requestId,
        agent_id: agent,
        text: outgoing.text,
        ...(outgoing.attachments.length ? { attachments: outgoing.attachments } : {}),
        thinking_effort: thinkingEffort,
        permission_mode: permissionForSubmit(),
      } as never);
    };
    // Save EVERY submitted line — chat messages and slash commands —
    // to up-arrow history. Previously only non-slash-handled inputs
    // landed in history; slash commands like `/channel` would
    // disappear after submit and ↑ wouldn't bring them back.
    setHistory((h) => {
      if (h[h.length - 1] === text) return h;
      appendHistory(text);
      return [...h, text].slice(-500);
    });
    if (text.startsWith('/')) {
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
      const handledDomain = handleDomainSlash(text, {
        client,
        pushSystem,
        openPicker: (kind) => setPickerKind(kind),
        currentConversation: conversationId,
        setConversationTitle,
        resetConversation: () => {
          setConversationId(undefined);
          setConversationTitle(undefined);
          setStreaming(null);
          setCommitted([]);
        },
        setHarnessesList,
        setProjectsList,
      });
      if (handledDomain) return;
      const handled = handleSlash(text, {
        client,
        pushSystem,
        clearCommitted: () => {
          setCommitted([]);
        },
        newSession: () => {
          setConversationId(undefined);
          setConversationTitle(undefined);
          setStreaming(null);
          setCommitted([]);
        },
        exit: () => app.exit(),
        openPicker: (kind) => setPickerKind(kind),
        openProviderAccounts: openAccountsPanel,
        openClaudeAccounts: () => openAccountsPanel('claude-code'),
        currentThinkingEffort: thinkingEffort,
        setThinkingEffort,
        currentPermissionMode: permissionMode,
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
            pushSystem('Stats not loaded yet — try again in a moment.');
            return;
          }
          const lines = [
            `OpenProgram · ${stats.agent?.name ?? '—'} · ${stats.agent?.model ?? '—'}`,
            `${stats.programs_count ?? 0} programs · ${stats.skills_count ?? 0} skills · ${stats.agents_count ?? 0} agents · ${stats.conversations_count ?? 0} sessions`,
          ];
          if (stats.top_programs?.length) {
            lines.push(`programs: ${stats.top_programs.map((p) => p.name).filter(Boolean).join(' · ')}`);
          }
          if (stats.top_skills?.length) {
            lines.push(`skills: ${stats.top_skills.map((s) => s.name).filter(Boolean).join(' · ')}`);
          }
          pushSystem(lines.join('\n'));
        },
        showAgentInfo: () => {
          const a = agentsList.find((x) => x.id === agent);
          if (!a) {
            pushSystem('No active agent.');
            return;
          }
          const lines = [
            `agent: ${a.name ?? a.id}  (${a.id})`,
            `model: ${renderModel(a.model) ?? '—'}`,
            `default: ${a.default ? 'yes' : 'no'}`,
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
        exportTranscript: (filename) => {
          const fname = filename ?? `openprogram-${Date.now()}.md`;
          const path = exportTarget(fname);
          const lines: string[] = [
            `# OpenProgram session ${conversationId ?? '(unsaved)'}`,
            `agent: ${agent ?? '—'}`,
            `model: ${model ?? '—'}`,
            '',
          ];
          for (const t of committed) {
            lines.push(`## ${t.role}`);
            lines.push('');
            lines.push(t.text);
            lines.push('');
            for (const tc of t.tools ?? []) {
              lines.push(`- tool: \`${tc.tool}\` ${tc.input ? `· ${tc.input}` : ''}`);
            }
            if ((t.tools ?? []).length) lines.push('');
          }
          writeFileSync(path, lines.join('\n'));
          return path;
        },
        currentAgent: agent,
        currentModel: model,
        currentConversation: conversationId,
        submitExecutionCommand: (operation, payload) => {
          const executionId = executionIdRef.current || streaming?.executionId;
          const expectedVersion = executionVersionRef.current;
          if (!executionId || typeof expectedVersion !== 'number') return false;
          client.send({
            type: 'execution.command',
            action: `execution.${operation}` as 'execution.steer' | 'execution.fork' | 'execution.retry',
            command_id: randomLocalId(),
            execution_id: executionId,
            expected_version: expectedVersion,
            payload,
          });
          return true;
        },
        setTheme: (name: string) => {
          if (!isThemeSetting(name)) return false;
          setThemeSetting(name);
          return true;
        },
        requestAliasesPrint: () => { sessionAliasesPrintRef.current = true; },
        submitChat: sendChat,
      });
      if (handled) return;
      // Not a TUI-local action — try the worker's unified command
      // registry (skill / user / project / plugin / mcp layers). The
      // rendered body becomes this turn's message, mirroring the web
      // composer's expansion semantics.
      const head = text.trim().split(/\s+/)[0]!.slice(1);
      if (findBackendCommand(head)) {
        void invokeBackendCommand(text, conversationId).then((res) => {
          if (res?.ok && res.kind === 'prompt' && res.rendered) {
            sendChat(res.rendered);
          } else if (res?.ok && res.kind === 'local') {
            sendChat(text);
          } else {
            pushSystem(res?.error || `/${head}: command failed to render.`);
          }
        });
        return;
      }
    }
    sendChat(text, attachments);
  };

  // The branch is free again (the turn finished or was stopped): the
  // oldest queued message becomes the next turn.
  useEffect(() => {
    if (activity || pickerKind || !queued.length) return;
    const [next, rest] = nextToSend(queuedRef.current);
    setQueued(rest);
    if (next) onSubmit(next.text, next.attachments);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activity, pickerKind, queued.length]);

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
    client, colors, pushSystem,
    pickerKind, pendingAttach, pendingDecisions,
    chosenChannel, chosenAccount, conversationId,
    modelsList, model, agentsList, harnessesList, projectsList, channelAccounts, branchesList,
    settingsRows, jobsList, selectedJob,
    registerForm, qrAscii, qrStatus, pastConversations,
    contextSearchQuery, searchResults, searchBaseDraft,
    thinkingEffort, permissionMode,
    accountsProviderId, accountsState, accountSelected, accountPendingAdd, accountLogin,
    setPickerKind, setPendingAttach, setPendingDecisions,
    setChosenChannel, setChosenAccount, setConversationId, setAgent,
    setQrAscii, setQrStatus, setCommitted, setStreaming, setRegisterForm,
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

  return (
    <KeybindingsProvider bindings={keybindings}>
    <ToolExpansionContext.Provider value={toolsExpanded}>
    <Shell mouseTracking={altScreen && !screenReader} mode={altScreen && !screenReader ? 'alt' : 'inline'}>
      <TranscriptViewport stickyBottom scrollRef={transcriptScrollRef}>
        <Messages
          committed={committed}
          streaming={streaming}
          welcome={pickerNode ? undefined : (stats ?? {})}
          fillWelcome={committed.length === 0 && !streaming && !pickerNode}
        />
      </TranscriptViewport>
      {activity ? (
        <Spinner
          verb={activity.verb}
          detail={
            streamRate !== undefined
              ? `${streamRate} chars/s${activity.detail ? ` · ${activity.detail}` : ''}`
              : activity.detail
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
      {pickerNode ? (
        pickerNode
      ) : (
        <PromptInput
          onSubmit={onSubmit}
          busy={!!activity}
          onCancel={onCancel}
          queued={queued}
          onQueue={(text, files) => {
            if (isUrgentSlashCommand(text)) {
              onSubmit(text, files);
              return;
            }
            setQueued((q) => enqueue(q, text, files));
          }}
          onTakeQueued={(index) => {
            const [row, rest] = takeAt(queuedRef.current, index);
            setQueued(rest);
            return row;
          }}
          onRemoveQueued={(index) => setQueued((q) => removeAt(q, index))}
          onAttachError={pushSystem}
          history={history}
          initialDraft={promptDraft}
          onDraftApplied={() => setPromptDraft(undefined)}
          // Per-session draft persistence keyed by the active
          // conversation id (or the "__new__" slot before one
          // exists). See apps/cli/src/utils/draftStore.ts.
          draftKey={conversationId ?? null}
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
          model={model}
          conversationId={conversationId}
          conversationTitle={conversationTitle}
          busy={!!activity}
          tokens={conversationId ? tokensByConv[conversationId] : undefined}
          permissionMode={permissionMode}
          thinkingEffort={thinkingEffort}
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
    </KeybindingsProvider>
  );
};
