import { noteOpened } from "@/lib/runtime-bridge/session/opened-conversation";
import { handleContextStats } from "@/lib/net/ws/frames/context";
import { branchSettingsPatch } from "@/lib/session-store/branch-settings";
import { translateText } from "@/lib/i18n";
import { wsRequest } from "@/lib/net/ws/ws-request";
import { followCheckout, sendRuntimeCommand } from "@/lib/runtime-bridge/session/session-load";
import { checkoutBranch } from "@/lib/runtime-bridge/session/checkout";
import { registerSessionHistory } from "@/lib/chat/history/session-history";
import { seedWholeRead } from "./session-history-loader";
import type { TurnWindow, WireTurn } from "@/lib/chat/transcript/model/history-window";
export { loadOlderSessionHistory } from "./session-history-loader";
/**
 * Conversation / branch / channel data layer.
 *
 * TS port of the legacy `public/js/shared/conversations.js`; `useWS`
 * calls the exported functions directly.
 */

import { conversationSummary } from "@/lib/session-store/conversation-summary";
import { setPrivateChat } from "@/lib/chat/private-chats";
import { conversationDetails, setConversationDetails, type ConversationDetails } from "@/lib/chat/conversation-details";
import {
  type ChannelRollbackSnapshot,
  draftChannelChoiceHost,
  switchDraftChannelChoice,
} from "../actions/draft-channel-choice";
import {
  branchRows,
  currentBranchLists,
  expireBranchList,
  expireBranchLists,
  setBranchRows,
  type BranchRow,
} from "@/lib/chat/branch-lists";
import { getSocket } from "@/lib/net/ws/socket";
import { rowToShow } from "@/lib/chat/history/row-to-show";
import { updateSessionGoal, type GoalState } from "@/lib/chat/goal-state";
import { updateSessionResearch, type Research } from "@/lib/research/session-research";
import { useTaskStore } from "@/lib/chat/transcript/task-blocks";
import { setWelcomeVisible } from "../helpers";
import { followShownChannel } from "@/lib/channels/channel-health";
import { applySessionAgentSettingsSnapshot, loadAgentSettings } from "../providers";
import {
  seedAntigravityPreset,
  seedSandboxState,
  seedSessionPermissionLoaded,
  writeSessionUiSnapshot,
} from "@/lib/session-store/session-ui-snapshot";
import {
  historyGraphShows,
  refreshHistoryContextRange,
  renderHistoryGraph,
  repaintBranchTags,
} from "../dag";
import { rowsOfTurns } from "@/lib/chat/transcript/model/turn-rows";
import { applyReadToView } from "@/lib/chat/transcript/apply-read";
import { isReadAhead } from "./read-ahead";
import { showNewChatRoute } from "@/lib/tabs/navigation/route";
import { useSessionStore } from "@/lib/session-store";
import {
  warmContextBreakdown,
  writeContextBreakdownCache,
} from "@/lib/chat/context-breakdown-cache";
import { findCenterTabGroup } from "@/lib/tabs/center-tab-groups";
import { isDraftSession, useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { navigate } from "@/lib/nav/navigate";
import { showToast } from "@/lib/format-utils/toast";

interface LegacyConv {
  id?: string;
  title?: string;
  channel?: string | null;
  account_id?: string | null;
  peer?: string | null;
  graph?: unknown;
  head_id?: string | null;
  run_active?: boolean;
  status?: string;
  [k: string]: unknown;
}

interface ChannelAccount {
  channel: string;
  account_id: string;
  name?: string;
  enabled?: boolean;
  configured?: boolean;
}

/** The app's single draft-channel-choice host, shared with the composer,
 *  the top-bar channel menu and the draft-persistence layer. */
const choiceHost = draftChannelChoiceHost;

function normalizeChannelPeer(raw: unknown): string | null {
  if (typeof raw === "string") {
    const clean = raw.trim();
    return clean || null;
  }
  if (raw && typeof raw === "object" && typeof (raw as { id?: unknown }).id === "string") {
    const clean = (raw as { id: string }).id.trim();
    return clean || null;
  }
  return null;
}

export function readConversationChannelState(sessionId: string): ChannelRollbackSnapshot {
  if (!sessionId) {
    return { channel: null, account_id: null, peer: null, peer_display: null };
  }
  const base = useSessionStore.getState().conversations[sessionId];
  const ch = typeof base?.channel === "string" && base.channel ? base.channel : null;
  const acct = typeof base?.account_id === "string" && base.account_id ? base.account_id : null;
  const peer = normalizeChannelPeer(base?.peer);
  const peerDisplay = typeof base?.peer_display === "string" && base.peer_display ? base.peer_display : null;
  return {
    channel: ch,
    account_id: acct,
    peer,
    peer_display: peerDisplay,
  };
}

export function applyConversationChannelState(
  sessionId: string,
  state: ChannelRollbackSnapshot,
  opts?: { refresh?: boolean },
): void {
  if (!sessionId) return;
  const conv = useSessionStore.getState().conversations[sessionId];
  if (conv) useSessionStore.getState().upsertConversation(conversationSummary({ ...conv, ...state }));
  if (opts?.refresh && sessionId === useSessionStore.getState().currentSessionId) {
    followShownChannel();
  }
}

/** List replies have a session key or are window-wide. Concurrent callers
 * share the same promise and deadline, scoped to the socket that asked. */
function listReads<T>() {
  const pending = new Map<string, {
    socket: WebSocket;
    promise: Promise<T[]>;
    finish: (rows: T[]) => void;
  }>();

  function read(key: string, frame: Record<string, unknown>): Promise<T[]> {
    const socket = getSocket();
    if (!socket || socket.readyState !== WebSocket.OPEN) return Promise.resolve([]);
    const previous = pending.get(key);
    if (previous?.socket === socket) return previous.promise;
    previous?.finish([]);

    let resolve!: (rows: T[]) => void;
    const promise = new Promise<T[]>((done) => { resolve = done; });
    const finish = (rows: T[]) => {
      if (pending.get(key)?.promise !== promise) return;
      pending.delete(key);
      clearTimeout(deadline);
      resolve(rows);
    };
    const deadline = setTimeout(() => finish([]), 3000);
    pending.set(key, { socket, promise, finish });
    try {
      socket.send(JSON.stringify(frame));
    } catch {
      finish([]);
    }
    return promise;
  }

  function receive(key: string, rows: T[]) {
    const request = pending.get(key);
    if (request && request.socket === getSocket()) request.finish(rows);
  }

  function dispose(socket: WebSocket) {
    for (const request of pending.values()) {
      if (request.socket === socket) request.finish([]);
    }
  }

  return { read, receive, dispose };
}

const accountReads = listReads<ChannelAccount>();
const branchReads = listReads<BranchRow>();

export function disposeConversationListReads(socket: WebSocket): void {
  accountReads.dispose(socket);
  branchReads.dispose(socket);
}

/* ===== Channel accounts ========================================== */

let channelAccountsCache: ChannelAccount[] | null = null;

export function invalidateChannelAccountsCache(): void {
  channelAccountsCache = null;
}

export function fetchChannelAccounts(): Promise<ChannelAccount[]> {
  if (channelAccountsCache) return Promise.resolve(channelAccountsCache);
  return accountReads.read("accounts", { action: "list_channel_accounts" });
}

export function onChannelAccountsMessage(rows: ChannelAccount[]): void {
  channelAccountsCache = Array.isArray(rows) ? rows : [];
  accountReads.receive("accounts", channelAccountsCache);
}

/* ===== Branches ================================================== */

export function fetchBranches(
  sessionId: string | null | undefined,
  opts?: { force?: boolean },
): Promise<BranchRow[]> {
  if (!sessionId) return Promise.resolve([]);
  if (!opts?.force && currentBranchLists().includes(sessionId)) return Promise.resolve(branchRows(sessionId));
  expireBranchList(sessionId);
  return branchReads.read(sessionId, { action: "list_branches", session_id: sessionId, include_graph: false });
}

interface BranchesListPayload {
  session_id?: string;
  branches?: BranchRow[];
  graph?: unknown;
  active?: string | null;
  trunk_head?: string | null;
}

export function onBranchesListMessage(payload: BranchesListPayload): void {
  if (!payload || !payload.session_id) return;
  const sid = payload.session_id;
  const rows = Array.isArray(payload.branches) ? payload.branches : [];
  setBranchRows(sid, rows, payload.active ?? null);
  branchReads.receive(sid, rows);
  if (sid === useSessionStore.getState().currentSessionId) {
    if (Array.isArray(payload.graph) && (typeof document === "undefined" || document.getElementById("historyPanel")?.getAttribute("aria-hidden") !== "true")) {
      renderHistoryGraph(payload.graph as never[], payload.active || null);
      refreshHistoryContextRange(sid);
      setConversationDetails(sid, { graph: payload.graph, head_id: payload.active || undefined });
      // 把当前分支头镜像进 Zustand，让订阅 store 的 React 组件（如 /context
      // 弹窗）在切分支时自动感知并重取当前分支的上下文。
      useSessionStore.getState().setHead(sid, payload.active || null);
    } else {
      repaintBranchTags();
    }
  }
}

export interface OpenSessionAtBranchOptions {
  split?: boolean;
  /** Optional caller session id (e.g. from a split pane or panel scope). */
  currentSessionId?: string | null;
}

function openSessionInSplitView(targetSessionId: string, currentSessionId: string | null): boolean {
  let state = useCenterTabs.getState();
  if (!state.tabs.length && currentSessionId) {
    const curTitle =
      useSessionStore.getState().conversations[currentSessionId]?.title || "";
    state.openSessionTab(currentSessionId, curTitle);
    state = useCenterTabs.getState();
  }
  const anchorTab =
    (currentSessionId
      ? state.tabs.find((t) => t.kind === "session" && t.sessionId === currentSessionId)
      : undefined) ?? state.tabs.find((t) => t.id === state.activeId);
  if (!anchorTab) return false;

  let peerTab = state.tabs.find((t) => t.kind === "session" && t.sessionId === targetSessionId);
  if (!peerTab) {
    const peerTitle =
      useSessionStore.getState().conversations[targetSessionId]?.title || "";
    state.openSessionTab(targetSessionId, peerTitle, { newTab: true });
    state = useCenterTabs.getState();
    peerTab = state.tabs.find((t) => t.kind === "session" && t.sessionId === targetSessionId);
  }
  if (!peerTab || peerTab.id === anchorTab.id) return false;

  let anchorGroup = findCenterTabGroup(state.groups, anchorTab.id);
  if (anchorGroup?.memberIds.includes(peerTab.id)) {
    state.setActive(peerTab.id);
    return true;
  }
  const peerGroup = findCenterTabGroup(state.groups, peerTab.id);
  if (peerGroup) {
    state.ungroupTab(peerTab.id);
    state = useCenterTabs.getState();
    anchorGroup = findCenterTabGroup(state.groups, anchorTab.id);
  }
  if (anchorGroup && anchorGroup.memberIds.length >= 2) {
    for (const memberId of anchorGroup.memberIds) {
      if (memberId !== anchorTab.id) state.ungroupTab(memberId);
    }
    state = useCenterTabs.getState();
    anchorGroup = findCenterTabGroup(state.groups, anchorTab.id);
  }
  const memberIndex = anchorGroup ? anchorGroup.memberIds.indexOf(anchorTab.id) + 1 : 1;
  return state.groupTab(peerTab.id, anchorTab.id, memberIndex, anchorGroup?.id);
}

/** Navigate to `targetSessionId` (or open side-by-side when `options.split` is
 *  true) and check out `targetHeadId` if provided. If the target session is
 *  mid-turn and refuses branch checkout, navigation still proceeds without
 *  raising a false error toast. */
export async function openSessionAtBranch(
  targetSessionId: string,
  targetHeadId?: string | null,
  options?: OpenSessionAtBranchOptions,
): Promise<{ ok: boolean; split: boolean }> {
  const sid = (targetSessionId || "").trim();
  const rawHead = typeof targetHeadId === "string" ? targetHeadId.trim() : "";
  const head = rawHead && rawHead !== "?" ? rawHead : undefined;
  if (!sid) return { ok: false, split: false };

  const store = useSessionStore.getState();
  const current =
    options?.currentSessionId ??
    store.activeChatKey ??
    store.currentSessionId ??
    null;

  if (sid === current) {
    if (!head) return { ok: true, split: false };
    return { ok: (await checkoutBranch(sid, head)).ok, split: false };
  }

  // A refusal does not keep the conversation from opening.
  if (head) await checkoutBranch(sid, head);

  if (options?.split) {
    const openedSplit = openSessionInSplitView(sid, current);
    if (openedSplit) {
      navigate("/s/" + sid);
      return { ok: true, split: true };
    }
  }

  navigate("/s/" + sid);
  return { ok: true, split: false };
}

export function onBranchCheckedOut(payload: {
  ok?: boolean;
  code?: string;
  active_branch_id?: string;
  session_id?: string;
  head_msg_id?: string;
  workspace_alignment?: import("@/lib/session-store/types").ConvSummary["workspace_alignment"];
}): void {
  if (!payload || !payload.ok || !payload.session_id) return;
  // Switching never waits for a turn; frames of the branch left stop
  // drawing from here on.
  followCheckout(payload.session_id, payload);
  const sessionStore = useSessionStore.getState();
  const existing = sessionStore.conversations[payload.session_id] ?? {
    id: payload.session_id,
    title: "",
  };
  sessionStore.upsertConversation({
    ...existing,
    workspace_alignment: payload.workspace_alignment,
  });
  expireBranchList(payload.session_id);
  if (payload.session_id === useSessionStore.getState().currentSessionId) {
    void fetchBranches(payload.session_id);
  }
}

export function onWorkspaceAlignmentResolved(payload: {
  ok?: boolean;
  session_id?: string;
  error?: string;
  workspace_alignment?: import("@/lib/session-store/types").ConvSummary["workspace_alignment"];
}): void {
  try {
    window.dispatchEvent(new CustomEvent("workspace-alignment-response", {
      detail: payload,
    }));
  } catch { /* defensive */ }
  if (!payload?.ok) {
    showToast(payload?.error || translateText("Workspace alignment failed", "工作目录对齐失败"));
    return;
  }
  if (!payload.session_id) return;
  const store = useSessionStore.getState();
  const existing = store.conversations[payload.session_id] ?? {
    id: payload.session_id,
    title: "",
  };
  store.upsertConversation({
    ...existing,
    workspace_alignment: payload.workspace_alignment,
  });
}

/* ===== New session =============================================== */

export function newSession(draftId?: string): void {
  // Clear both session sources synchronously before SPA navigation. Otherwise
  // CenterTabStrip can observe /chat with the previous session id and replace
  // a newly claimed draft tab with that stale session.
  noteOpened(null);
  const store = useSessionStore.getState();
  switchDraftChannelChoice(
    choiceHost,
    store.activeChatKey ?? store.currentSessionId,
    draftId,
  );
  if (draftId) store.setCurrentDraft(draftId);
  else store.setCurrentConv(null);

  showNewChatRoute();
  const container = document.getElementById("chatMessages");
  if (container) {
    Array.from(container.children).forEach((ch) => {
      if (ch.id === "welcome-mount" || ch.id === "messages-mount") return;
      container.removeChild(ch);
    });
  }
  setWelcomeVisible(true);
  renderHistoryGraph([], null);
  void loadAgentSettings();
  followShownChannel();
  expireBranchLists();
}

/* ===== Load session ============================================== */

export function loadSessionData(data: LegacyConv): void {
  const id = data.id as string;
  if ((data.summary as { private?: boolean } | null | undefined)?.private) setPrivateChat(id, true);
  if (Array.isArray(data.running_branches)) {
    const running = data.running_branches;
    const runSeq = data.run_seq;
    void import("@/lib/chat/run/other-branch-runs").then(({ useOtherBranchRuns }) => {
      useOtherBranchRuns.getState().seed(id, running, runSeq);
    });
  }
  const loadedSettings = data.settings as Record<string, unknown> | undefined;
  if (loadedSettings) {
    if ("external_permission_preset" in loadedSettings && (id === useSessionStore.getState().currentSessionId || !isReadAhead(id))) {
      const preset = typeof loadedSettings.external_permission_preset === "string" && loadedSettings.external_permission_preset
        ? loadedSettings.external_permission_preset
        : null;
      seedAntigravityPreset(preset);
    }
    const store = useSessionStore.getState();
    const branchId = typeof data.active_branch_id === "string" ? data.active_branch_id : null;
    store.setComposerSettings(branchSettingsPatch(store.composerSettingsBySession[id] ?? {}, branchId, loadedSettings), id);
    if (loadedSettings.permission_mode !== undefined || loadedSettings.permission_version !== undefined) {
      seedSessionPermissionLoaded(id, branchId);
    }
    if (typeof loadedSettings.sandbox === "boolean") {
      seedSandboxState(id, branchId, {
        sandbox: loadedSettings.sandbox,
        sandbox_available: loadedSettings.sandbox_available as boolean | undefined,
        sandbox_unavailable_reason: (loadedSettings.sandbox_unavailable_reason as string | null | undefined) ?? null,
        sandbox_limits_writing_only: loadedSettings.sandbox_limits_writing_only === true,
      });
    }
    if (!isDraftSession(id)) {
      writeSessionUiSnapshot(id, {
        harness: typeof loadedSettings.harness === "string" && loadedSettings.harness ? loadedSettings.harness : null,
        harness_agent: typeof loadedSettings.harness_agent === "string" && loadedSettings.harness_agent ? loadedSettings.harness_agent : null,
        permission_mode: typeof loadedSettings.permission_mode === "string" && loadedSettings.permission_mode ? loadedSettings.permission_mode : null,
        ...(typeof loadedSettings.sandbox === "boolean" ? { sandbox: loadedSettings.sandbox } : {}),
        ...(typeof loadedSettings.external_permission_preset === "string"
          ? { external_permission_preset: loadedSettings.external_permission_preset }
          : {}),
      });
    }
  }
  const embeddedAgentSettings = (data as { agent_settings?: Record<string, unknown> | null }).agent_settings;
  if (embeddedAgentSettings && typeof embeddedAgentSettings === "object") {
    applySessionAgentSettingsSnapshot(id, embeddedAgentSettings as never, {
      updateFocused: id === useSessionStore.getState().currentSessionId,
    });
  }
  const embeddedBranches = (data as { branches?: BranchesListPayload | null }).branches;
  const hasBranches = embeddedBranches?.session_id === id && Array.isArray(embeddedBranches.branches);
  if (hasBranches) onBranchesListMessage(embeddedBranches);
  const turns = (data.turns as WireTurn[] | undefined) ?? [];
  const window = data.window as TurnWindow | undefined;
  // A conversation still held keeps the older pages it read (seedWholeRead).
  const served = window ? seedWholeRead(id, turns, window) : rowsOfTurns(turns);
  if (!window) registerSessionHistory(id, window);
  setConversationDetails(id, data as ConversationDetails);
  // A draft's provisional key has no conversation yet: a load of it never
  // adds a row to the list.
  if (!isDraftSession(id)) {
    const held = useSessionStore.getState().conversations[id];
    const row: Record<string, unknown> = { ...held, id };
    // `summary` is the row as the list has it: only it knows that the conversation waits for the person.
    // The conversation's own fields stand where it says nothing, or an older linked computer sends none.
    for (const [field, value] of Object.entries(data)) if (value !== undefined) row[field] = value;
    for (const [field, value] of Object.entries((data.summary as object | null | undefined) ?? {})) {
      if (value !== undefined && value !== null) row[field] = value;
    }
    // The computer that keeps the chat answers, with its own id of the project;
    // the row of the list has the id the project has here.
    if (held?.project_id) row.project_id = held.project_id;
    useSessionStore.getState().upsertConversation(conversationSummary(row));
  }
  // A slow session load must not overwrite a newer HTTP or live Goal update.
  try {
    const loaded = data as { goal?: GoalState | null; research?: Research | null };
    if (loaded.goal !== undefined) updateSessionGoal(id, loaded.goal);
    if (loaded.research !== undefined) updateSessionResearch(id, loaded.research);
  } catch { /* defensive */ }
  const loadedPlans = (data as { todo_plans?: unknown }).todo_plans;
  if (Array.isArray(loadedPlans)) useTaskStore.getState().setAll(id, loadedPlans);
  // 清 transcript skeleton — 不能只在 currentSessionId 分支里清:
  // 回包晚到、用户已切走时, loading 态若还指着这个 id 也要释放。
  const st = useSessionStore.getState();
  if (st.transcriptLoadingId === id) st.setTranscriptLoading(null);
  // Every read lands in its view, focused or not: a split pane draws from it.
  applyReadToView(id, served);

  // A graph reply already includes the branch rows. Choose one read for
  // this view, including split panes whose rows were absent from the load.
  const focused = id === useSessionStore.getState().currentSessionId;
  if (focused && historyGraphShows() && !(hasBranches && Array.isArray(embeddedBranches.graph))) {
    sendRuntimeCommand({ action: "list_branches", session_id: id });
  } else if (!hasBranches) {
    void fetchBranches(id, { force: true });
  }
  if (!focused) return;

  followShownChannel();

  renderSessionMessages(id);
  refreshFocusedSession(id, data.context_stats, Boolean(embeddedAgentSettings));
}

/** Focus moved to a session a split pane already shows and keeps current:
 *  refresh what follows the focused session (status, branches, provider,
 *  agent settings, context) from the loaded data. The transcript and its
 *  history window stay as the pane holds them; a reload would reset that
 *  window to the latest page and back. */
export function focusLoadedSession(id: string): void {
  followShownChannel();
  expireBranchList(id);
  void fetchBranches(id);
  refreshFocusedSession(id, conversationDetails(id).context_stats);
}

function refreshFocusedSession(id: string, contextStats: unknown, skipAgentSettingsFetch = false): void {
  if (!skipAgentSettingsFetch) {
    void loadAgentSettings();
  }
  const headId = conversationDetails(id).head_id ?? null;
  const incoming = contextStats as { breakdown?: object } | undefined;
  if (incoming?.breakdown) {
    writeContextBreakdownCache(id, headId, incoming.breakdown as never);
  }
  if (contextStats) {
    handleContextStats(contextStats as never, id);
  }
  // Only hit GET /context when the session payload had no snapshot.
  if (!incoming?.breakdown) {
    warmContextBreakdown(id, headId, { focus: true });
  }
  // Viewport hooks restore history anchors after this data commit. Saved
  // pixels from a larger cached window are invalid in the latest page.

}

/* ===== Render session messages =================================== */

// Clear #chatMessages WITHOUT destroying the React portal hosts.
function clearChatMessages(container: HTMLElement | null): void {
  if (!container) return;
  Array.from(container.children).forEach((ch) => {
    if (ch.id === "welcome-mount" || ch.id === "messages-mount") return;
    container.removeChild(ch);
  });
}

export function renderSessionMessages(sessionId: string): void {
  const container = document.getElementById("chatMessages");

  if (!(useSessionStore.getState().messageOrder[sessionId]?.length)) {
    clearChatMessages(container);
    setWelcomeVisible(true);
    return;
  }

  setWelcomeVisible(false);
  clearChatMessages(container);

  const { graph, head_id: headId } = conversationDetails(sessionId);
  renderHistoryGraph((graph as never[]) || [], headId || null);
  if (useSessionStore.getState().currentSessionId) {
    refreshHistoryContextRange(useSessionStore.getState().currentSessionId);
  }
  const chatContainer = document.getElementById("chatMessages");
  if (chatContainer) {
    // The store's run state, which already refused a stale snapshot: a load
    // built while the turn ran, arriving after it ended, must not leave Edit
    // and Retry disabled.
    const isRunning = Boolean(useSessionStore.getState().runningTasks[sessionId]);
    chatContainer.setAttribute("data-run-active", isRunning ? "true" : "false");
  }

  const pivot = rowToShow.message;
  if (pivot && container) {
    rowToShow.message = null;
    let pivotEl: Element | null = null;
    const key = window.CSS && CSS.escape ? CSS.escape(pivot) : pivot;
    const matches = container.querySelectorAll(
      '[data-msg-id="' + key + '"], [data-msg-ids~="' + key + '"]',
    );
    if (matches.length) pivotEl = matches[0];
    if (pivotEl) {
      requestAnimationFrame(() => {
        (pivotEl as HTMLElement).scrollIntoView({ behavior: "auto", block: "start" });
      });
      return;
    }
  }

}

/* ===== window bridge ============================================= */

// Still read through `window` by components/page-shell.tsx, which paints a
// cached transcript before this module's importers have run.
