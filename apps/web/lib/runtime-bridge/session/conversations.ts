import { adoptCheckedOutBranch, pendingBranchSettings } from "@/lib/agents/branch-settings";
import { branchSettingsPatch } from "@/lib/session-store/branch-settings";
import { translateText } from "@/lib/i18n";
import { wsRequest } from "@/lib/net/ws/ws-request";
import { onChanged } from "@/lib/net/ws/changes";
import { sendRuntimeCommand } from "@/lib/runtime-bridge/session/session-load";
import { registerSessionHistory } from "@/lib/chat/history/session-history";
import { seedWholeRead } from "./session-history-loader";
import type { TurnWindow, WireTurn } from "@/lib/chat/history/history-window";
export { loadOlderSessionHistory } from "./session-history-loader";
/**
 * Conversation / branch / channel data layer.
 *
 * TS port of the legacy `public/js/shared/conversations.js`; `useWS`
 * calls the exported functions directly.
 */

import { mirrorUpsertConv } from "./conv-store-mirror";
import {
  type ChannelRollbackSnapshot,
  draftChannelChoiceHost,
  switchDraftChannelChoice,
} from "../actions/draft-channel-choice";
import { runtimeState, getSocket, type TreeEntry } from "@/lib/runtime-bridge/state";
import { updateSessionGoal } from "../actions/goal-state";
import { useTaskStore } from "@/lib/chat/transcript/task-blocks";
import { setWelcomeVisible } from "../helpers";
import {
  refreshStatusSource,
  setChannelHealth,
} from "../ui";
import { applySessionAgentSettingsSnapshot, loadAgentSettings } from "../providers";
import {
  seedAntigravityPreset,
  seedSandboxState,
  seedSessionPermissionLoaded,
  writeSessionUiSnapshot,
} from "@/lib/session-store/session-ui-snapshot";
import {
  refreshHistoryContextRange,
  renderHistoryGraph,
  repaintBranchTags,
} from "../dag";
import { rowsOfTurns } from "@/lib/chat/transcript/turn-rows";
import { applyReadToView } from "@/lib/chat/transcript/apply-read";
import { isReadAhead } from "./read-ahead";
import { showNewChatRoute } from "@/lib/tabs/navigation/route";
import { useSessionStore } from "@/lib/session-store";
import {
  warmContextBreakdown,
  writeContextBreakdownCache,
} from "@/lib/chat/context-breakdown-cache";
import { pushBranchInfo } from "@/lib/tabs/top-bar-sync";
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

interface TreeNode extends TreeEntry {
  children?: TreeNode[];
  params?: Record<string, unknown>;
  output?: unknown;
}

interface BranchRow {
  head_msg_id?: string;
  head_id?: string;
  name?: string;
  active?: boolean;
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

/** `runtimeState.conversations` typed as this module's richer conv shape. */
function convs(): Record<string, LegacyConv> {
  return runtimeState.conversations as unknown as Record<string, LegacyConv>;
}

/* ===== Channel icons ============================================= */

export function channelIcon(plat: string): string {
  const letter = ((plat || "?")[0] || "?").toUpperCase();
  return '<span class="provider-icon-letter">' + letter + "</span>";
}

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

/** Read current channel fields from ``runtimeState.conversations`` or ``useSessionStore``. */
export function readConversationChannelState(sessionId: string): ChannelRollbackSnapshot {
  if (!sessionId) {
    return { channel: null, account_id: null, peer: null, peer_display: null };
  }
  const conv = runtimeState.conversations[sessionId] as
    | (Record<string, unknown> & Partial<ChannelRollbackSnapshot>)
    | undefined;
  const storeConv = useSessionStore.getState().conversations[sessionId] as unknown as
    | Record<string, unknown>
    | undefined;
  const base = conv ?? storeConv;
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

/** Patch channel fields in both legacy `runtimeState.conversations` and Zustand `useSessionStore`. */
export function applyConversationChannelState(
  sessionId: string,
  state: ChannelRollbackSnapshot,
  opts?: { refresh?: boolean },
): void {
  if (!sessionId) return;
  const conv = runtimeState.conversations[sessionId] as
    | (Record<string, unknown> & Partial<ChannelRollbackSnapshot>)
    | undefined;
  const storeConv = useSessionStore.getState().conversations[sessionId] as unknown as
    | Record<string, unknown>
    | undefined;
  const base = conv ?? storeConv;
  if (conv) {
    conv.channel = state.channel;
    conv.account_id = state.account_id;
    conv.peer = state.peer;
    conv.peer_display = state.peer_display;
  }
  if (base) {
    mirrorUpsertConv({
      ...base,
      id: sessionId,
      channel: state.channel,
      account_id: state.account_id,
      peer: state.peer,
      peer_display: state.peer_display,
    });
  }
  if (opts?.refresh && sessionId === runtimeState.currentSessionId) {
    refreshStatusSource();
    refreshChannelBadge();
  }
}

/* ===== Channel health ============================================ */

// Read when the Worker says this account's status changed (``channels``
// frames keyed ``<channel>:<account>``), not on a timer.
let channelHealthStop: (() => void) | null = null;
let channelHealthKey: string | null = null;

export function stopChannelHealthPoll(): void {
  channelHealthStop?.();
  channelHealthStop = null;
  channelHealthKey = null;
  setChannelHealth("unknown");
}

export function startChannelHealthPoll(channel: string, accountId?: string): void {
  const key = channel + ":" + (accountId || "default");
  if (channelHealthKey === key) return;
  stopChannelHealthPoll();
  channelHealthKey = key;
  // A "reconnecting" mark runs out on its own; read once more then.
  let recheck: ReturnType<typeof setTimeout> | null = null;

  function probe(): void {
    if (channelHealthKey !== key) return;
    const url =
      "/api/channels/" +
      encodeURIComponent(channel) +
      "/" +
      encodeURIComponent(accountId || "default") +
      "/status";
    fetch(url, { cache: "no-store" })
      .then((r) => r.json() as Promise<{ alive?: unknown; state?: unknown; recheck_in?: unknown }>)
      .then((data) => {
        if (channelHealthKey !== key) return;
        let state = "err";
        if (data.alive) state = "ok";
        else if (data.state === "unknown") state = "warn";
        setChannelHealth(state);
        if (recheck) clearTimeout(recheck);
        recheck = typeof data.recheck_in === "number"
          ? setTimeout(probe, (data.recheck_in + 0.5) * 1000)
          : null;
      })
      .catch(() => {
        if (channelHealthKey !== key) return;
        setChannelHealth("err");
      });
  }
  probe();
  const off = onChanged("channels", (keys) => {
    if (keys === null || keys.includes(key)) probe();
  });
  channelHealthStop = () => {
    off();
    if (recheck) clearTimeout(recheck);
  };
}

/* ===== Channel accounts ========================================== */

let channelAccountsCache: ChannelAccount[] | null = null;
let channelAccountsWaiters: Array<(v: ChannelAccount[]) => void> = [];
let channelAccountsInFlight = false;
let channelAccountsTimer: ReturnType<typeof setTimeout> | null = null;

export function invalidateChannelAccountsCache(): void {
  channelAccountsCache = null;
}

export function fetchChannelAccounts(): Promise<ChannelAccount[]> {
  if (channelAccountsCache) return Promise.resolve(channelAccountsCache);
  return new Promise((res) => {
    channelAccountsWaiters.push(res);
    if (channelAccountsInFlight) return;
    const sock = getSocket();
    if (!sock || sock.readyState !== WebSocket.OPEN) {
      const waiters = channelAccountsWaiters;
      channelAccountsWaiters = [];
      for (const w of waiters) w([]);
      return;
    }
    channelAccountsInFlight = true;
    sock.send(JSON.stringify({ action: "list_channel_accounts" }));
    channelAccountsTimer = setTimeout(() => {
      channelAccountsInFlight = false;
      channelAccountsTimer = null;
      const waiters = channelAccountsWaiters;
      channelAccountsWaiters = [];
      const fallback = channelAccountsCache || [];
      for (const w of waiters) w(fallback);
    }, 3000);
  });
}

export function onChannelAccountsMessage(rows: ChannelAccount[]): void {
  channelAccountsCache = Array.isArray(rows) ? rows : [];
  channelAccountsInFlight = false;
  if (channelAccountsTimer) {
    clearTimeout(channelAccountsTimer);
    channelAccountsTimer = null;
  }
  if (channelAccountsWaiters.length) {
    const waiters = channelAccountsWaiters;
    channelAccountsWaiters = [];
    for (const fn of waiters) fn(channelAccountsCache);
  }
}

export function refreshChannelBadge(): void {
  refreshStatusSource();
}

/* ===== Branches ================================================== */

const branchesByConv = runtimeState._branchesByConv as Record<string, BranchRow[]>;
const branchesPending: Record<string, (v: BranchRow[]) => void> = {};
const branchTokensByConv: Record<string, Record<string, unknown>> = {};

export function fetchBranches(
  sessionId: string | null | undefined,
  opts?: { force?: boolean },
): Promise<BranchRow[]> {
  if (!sessionId) return Promise.resolve([]);
  const force = !!(opts && opts.force);
  if (force) delete branchesByConv[sessionId];
  if (branchesByConv[sessionId]) return Promise.resolve(branchesByConv[sessionId]);
  if (branchesPending[sessionId]) {
    return new Promise((res) => {
      const prev = branchesPending[sessionId];
      branchesPending[sessionId] = (v) => {
        prev(v);
        res(v);
      };
    });
  }
  return new Promise((res) => {
    branchesPending[sessionId] = res;
    const sock = getSocket();
    if (sock && sock.readyState === WebSocket.OPEN) {
      sock.send(JSON.stringify({ action: "list_branches", session_id: sessionId, include_graph: false }));
    } else {
      delete branchesPending[sessionId];
      res([]);
    }
    setTimeout(() => {
      if (branchesPending[sessionId] === res) {
        delete branchesPending[sessionId];
        res(branchesByConv[sessionId] || []);
      }
    }, 3000);
  });
}

interface BranchesListPayload {
  session_id?: string;
  branches?: BranchRow[];
  graph?: unknown;
  active?: string | null;
  trunk_head?: string | null;
}

// HEAD 位置元数据（active head / 主干 tip），供顶栏 chip 判断
// "main / 分支名 / detached" 三态。
const branchMetaByConv: Record<
  string,
  { active?: string | null; trunk?: string | null }
> = {};

/** What each conversation's last branch list said, as one string: a
 *  listener that reads from the Worker on `branches-updated` skips a list
 *  that says what the one before it did (a conversation's branches arrive
 *  with it and again as the answer to `list_branches`). */
const branchSignatureByConv: Record<string, string> = {};

export function onBranchesListMessage(payload: BranchesListPayload): void {
  if (!payload || !payload.session_id) return;
  const sid = payload.session_id;
  const rows = Array.isArray(payload.branches) ? payload.branches : [];
  branchesByConv[sid] = rows;
  branchSignatureByConv[sid] = JSON.stringify([payload.active ?? null, payload.trunk_head ?? null, rows]);
  branchMetaByConv[sid] = {
    active: payload.active ?? null,
    trunk: payload.trunk_head ?? null,
  };
  if (branchesPending[sid]) {
    const fn = branchesPending[sid];
    delete branchesPending[sid];
    fn(rows);
  }
  if (sid === runtimeState.currentSessionId) {
    refreshBranchBadge();
    renderBranchesPanel();
    if (Array.isArray(payload.graph) && (typeof document === "undefined" || document.getElementById("historyPanel")?.getAttribute("aria-hidden") !== "true")) {
      renderHistoryGraph(payload.graph as never[], payload.active || null);
      refreshHistoryContextRange(sid);
      const conv = convs()[sid];
      if (conv) {
        conv.graph = payload.graph;
        if (payload.active) conv.head_id = payload.active;
      }
      // 把当前分支头镜像进 Zustand，让订阅 store 的 React 组件（如 /context
      // 弹窗）在切分支时自动感知并重取当前分支的上下文。
      useSessionStore.getState().setHead(sid, payload.active || null);
    } else {
      repaintBranchTags();
    }
  } else if (typeof window !== "undefined") {
    window.dispatchEvent(new CustomEvent("peer-branches-updated", { detail: { sessionId: sid } }));
  }
}

export async function refreshBranchTokens(): Promise<void> {
  const sid = runtimeState.currentSessionId;
  if (!sid) return;
  try {
    const r = await fetch(
      "/api/sessions/" + encodeURIComponent(sid) + "/branches/tokens",
    );
    if (!r.ok) return;
    const d = await r.json() as { branches?: Array<{ head_id?: unknown }> };
    const map: Record<string, unknown> = {};
    (Array.isArray(d.branches) ? d.branches : []).forEach((b) => {
      if (b && typeof b.head_id === "string") map[b.head_id] = b;
    });
    branchTokensByConv[sid] = map;
    renderBranchesPanel();
  } catch {
    /* ignore */
  }
}

// React <BranchesPanel /> listens for this event and re-reads
// `runtimeState._branchesByConv`.
function renderBranchesPanel(): void {
  const sessionId = runtimeState.currentSessionId || null;
  window.dispatchEvent(new CustomEvent("branches-updated", {
    detail: { sessionId, signature: sessionId ? branchSignatureByConv[sessionId] ?? null : null },
  }));
}

/** Checkouts whose caller handles a refusal itself. */
const answeredCheckouts = new Set<string>();

/** Move the conversation to `headMsgId`. Resolves to the server's answer;
 *  a refusal is the caller's to show. */
export async function checkoutBranch(sessionId: string, headMsgId: string): Promise<{ ok: boolean; code?: string }> {
  await pendingBranchSettings(sessionId);
  const key = `${sessionId}\n${headMsgId}`;
  answeredCheckouts.add(key);
  try {
    const reply = await wsRequest<{ session_id?: string; head_msg_id?: string; ok?: boolean; code?: string }>(
      "checkout_branch", { session_id: sessionId, head_msg_id: headMsgId }, "branch_checked_out",
      (data) => data?.session_id === sessionId && data?.head_msg_id === headMsgId, 8000);
    if (reply?.ok) sendRuntimeCommand({ action: "load_session", session_id: sessionId });
    return { ok: !!reply?.ok, code: reply?.code };
  } finally {
    answeredCheckouts.delete(key);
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
      useSessionStore.getState().conversations[currentSessionId]?.title ||
      (runtimeState.conversations[currentSessionId] as { title?: string } | undefined)?.title ||
      "";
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
      useSessionStore.getState().conversations[targetSessionId]?.title ||
      (runtimeState.conversations[targetSessionId] as { title?: string } | undefined)?.title ||
      "";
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
    runtimeState.currentSessionId ??
    null;

  if (sid === current) {
    if (!head) return { ok: true, split: false };
    const sock = getSocket();
    if (sock && sock.readyState === WebSocket.OPEN) {
      const res = await checkoutBranch(sid, head);
      return { ok: res.ok, split: false };
    }
    sendRuntimeCommand({ action: "checkout_branch", session_id: sid, head_msg_id: head });
    sendRuntimeCommand({ action: "load_session", session_id: sid });
    return { ok: true, split: false };
  }

  if (head) {
    const sock = getSocket();
    if (sock && sock.readyState === WebSocket.OPEN) {
      try {
        await checkoutBranch(sid, head);
      } catch {
        /* ignore refusal/timeout when target session is mid-turn so navigation still succeeds */
      }
    } else {
      sendRuntimeCommand({ action: "checkout_branch", session_id: sid, head_msg_id: head });
    }
  }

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
  if (payload?.ok === false && !answeredCheckouts.has(`${payload.session_id}\n${payload.head_msg_id}`)) {
    showToast(translateText("Could not switch branches.", "切换分支失败。"), { tone: "error" });
  }
  if (!payload || !payload.ok || !payload.session_id) return;
  // Switching never waits for a turn; frames of the branch left stop
  // drawing from here on.
  adoptCheckedOutBranch(payload.session_id, payload);
  const sessionStore = useSessionStore.getState();
  const existing = sessionStore.conversations[payload.session_id] ?? {
    id: payload.session_id,
    title: "",
  };
  sessionStore.upsertConversation({
    ...existing,
    workspace_alignment: payload.workspace_alignment,
  });
  delete branchesByConv[payload.session_id];
  if (payload.session_id === runtimeState.currentSessionId) {
    fetchBranches(payload.session_id).then(() => refreshBranchBadge());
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
    showToast(payload?.error || "Workspace alignment failed");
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

export function refreshBranchBadge(): void {
  // React's BranchesPanel renders off the store.
  pushBranchInfo();
}

/* ===== New session =============================================== */

export function newSession(draftId?: string): void {
  // Clear both session sources synchronously before SPA navigation. Otherwise
  // CenterTabStrip can observe /chat with the previous session id and replace
  // a newly claimed draft tab with that stale session.
  runtimeState.currentSessionId = null;
  const store = useSessionStore.getState();
  switchDraftChannelChoice(
    choiceHost,
    store.activeChatKey ?? store.currentSessionId,
    draftId,
  );
  if (draftId) store.setCurrentDraft(draftId);
  else store.setCurrentConv(null);

  showNewChatRoute();
  Object.keys(runtimeState.pendingResponses).forEach(
    (k) => delete runtimeState.pendingResponses[k],
  );
  runtimeState.trees.length = 0;
  const container = document.getElementById("chatMessages");
  if (container) {
    Array.from(container.children).forEach((ch) => {
      if (ch.id === "welcome-mount" || ch.id === "messages-mount") return;
      container.removeChild(ch);
    });
  }
  refreshChannelBadge();
  setWelcomeVisible(true);
  renderBranchesPanel();
  renderHistoryGraph([], null);
  void loadAgentSettings();
  refreshStatusSource();
  Object.keys(branchesByConv).forEach((k) => delete branchesByConv[k]);
  refreshBranchBadge();
}

/* ===== Load session ============================================== */

export function loadSessionData(data: LegacyConv): void {
  const id = data.id as string;
  if (Array.isArray(data.running_branches)) {
    const running = data.running_branches;
    const runSeq = data.run_seq;
    void import("@/lib/chat/run/other-branch-runs").then(({ useOtherBranchRuns }) => {
      useOtherBranchRuns.getState().seed(id, running, runSeq);
    });
  }
  const loadedSettings = data.settings as Record<string, unknown> | undefined;
  if (loadedSettings) {
    if ("external_permission_preset" in loadedSettings && (id === runtimeState.currentSessionId || !isReadAhead(id))) {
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
      updateFocused: id === runtimeState.currentSessionId,
    });
  }
  const embeddedBranches = (data as { branches?: BranchesListPayload | null }).branches;
  if (embeddedBranches && typeof embeddedBranches === "object" && embeddedBranches.session_id) {
    onBranchesListMessage(embeddedBranches);
  }
  const turns = (data.turns as WireTurn[] | undefined) ?? [];
  const window = data.window as TurnWindow | undefined;
  // A conversation still held keeps the older pages it read (seedWholeRead).
  const served = window ? seedWholeRead(id, turns, window) : rowsOfTurns(turns);
  if (!window) registerSessionHistory(id, window);
  const map = convs();
  // Merge data into existing conv. data 里没有的字段 (例如 created_at)
  // 不该被覆盖为 undefined; 显式 filter 一下 data 里的 undefined 值.
  const cleanedData: Record<string, unknown> = {};
  const summary = (data as { summary?: Record<string, unknown> | null }).summary;
  if (summary && typeof summary === "object") {
    for (const [k, v] of Object.entries(summary)) {
      if (v !== undefined) cleanedData[k] = v;
    }
  }
  for (const [k, v] of Object.entries(data)) {
    if (
      v !== undefined
      && k !== "summary"
      && k !== "goal"
      && k !== "todos"
      && k !== "todo_plans"
      && k !== "turns"
      && k !== "window"
      && k !== "agent_settings"
      && k !== "branches"
    ) {
      cleanedData[k] = v;
    }
  }
  map[id] = Object.assign({}, map[id] || {}, cleanedData);
  // Keep the sidebar's store entry in sync with the freshly-loaded
  // session's summary fields (title / channel / preview / flags). A draft's
  // provisional key has no conversation yet: a load of it never adds a row.
  if (!isDraftSession(id)) mirrorUpsertConv(map[id] as Record<string, unknown>);
  // A slow session load must not overwrite a newer HTTP or live Goal update.
  try {
    const loaded = data as { goal?: { version?: number } | null };
    if (loaded.goal !== undefined) updateSessionGoal(id, loaded.goal);
  } catch { /* defensive */ }
  const loadedPlans = (data as { todo_plans?: unknown }).todo_plans;
  if (Array.isArray(loadedPlans)) useTaskStore.getState().setAll(id, loadedPlans);
  // 清 transcript skeleton — 不能只在 currentSessionId 分支里清:
  // 回包晚到、用户已切走时, loading 态若还指着这个 id 也要释放。
  const st = useSessionStore.getState();
  if (st.transcriptLoadingId === id) st.setTranscriptLoading(null);
  // Every read lands in its view, focused or not: a split pane draws from it.
  applyReadToView(id, served);
  if (id !== runtimeState.currentSessionId) return;

  // `refreshChannelBadge` is just `refreshStatusSource` — one call covers
  // both of the legacy pair here.
  refreshStatusSource();
  if (!(embeddedBranches && typeof embeddedBranches === "object" && embeddedBranches.session_id)) {
    delete branchesByConv[id];
    fetchBranches(id).then(() => refreshBranchBadge());
  }

  renderSessionMessages(map[id]);
  refreshFocusedSession(id, data, Boolean(embeddedAgentSettings));
}

/** Focus moved to a session a split pane already shows and keeps current:
 *  refresh what follows the focused session (status, branches, provider,
 *  agent settings, context) from the loaded data. The transcript and its
 *  history window stay as the pane holds them; a reload would reset that
 *  window to the latest page and back. */
export function focusLoadedSession(id: string): void {
  const conv = convs()[id] as LegacyConv | undefined;
  if (!conv) return;
  refreshStatusSource();
  delete branchesByConv[id];
  fetchBranches(id).then(() => refreshBranchBadge());
  refreshFocusedSession(id, conv, false);
}

function refreshFocusedSession(id: string, data: LegacyConv, skipAgentSettingsFetch = false): void {
  const map = convs();
  const fts = (data.function_trees as TreeNode[] | undefined) || [];
  for (const ft of fts) {
    if (ft && (ft.path || ft.name)) runtimeState.trees.push(ft);
  }
  if (!skipAgentSettingsFetch) {
    void loadAgentSettings();
  }
  const headId = (map[id] as { head_id?: string | null }).head_id ?? null;
  const incoming = data.context_stats as { breakdown?: object } | undefined;
  if (incoming?.breakdown) {
    writeContextBreakdownCache(id, headId, incoming.breakdown as never);
  }
  if (data.context_stats) {
    // Lazy: chat-handlers imports this module, so a static import cycles.
    void import("./chat-handlers").then((m) =>
      m.handleChatResponse(data.context_stats as never),
    );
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

export function renderSessionMessages(conv: LegacyConv): void {
  const container = document.getElementById("chatMessages");
  runtimeState.trees.length = 0;

  if (!conv.id || !(useSessionStore.getState().messageOrder[conv.id]?.length)) {
    clearChatMessages(container);
    setWelcomeVisible(true);
    return;
  }

  setWelcomeVisible(false);
  clearChatMessages(container);

  renderHistoryGraph((conv.graph as never[]) || [], conv.head_id || null);
  if (runtimeState.currentSessionId) {
    refreshHistoryContextRange(runtimeState.currentSessionId);
  }
  const chatContainer = document.getElementById("chatMessages");
  if (chatContainer) {
    // The store's run state, which already refused a stale snapshot: a load
    // built while the turn ran, arriving after it ended, must not leave Edit
    // and Retry disabled.
    const isRunning = Boolean(conv.id && useSessionStore.getState().runningTasks[String(conv.id)]);
    chatContainer.setAttribute("data-run-active", isRunning ? "true" : "false");
  }

  if (!runtimeState.isRunning) {
    Object.keys(runtimeState.pendingResponses).forEach((k) => {
      delete runtimeState.pendingResponses[k];
    });
  }

  const pivot = runtimeState._postCheckoutScrollTo;
  if (pivot && container) {
    runtimeState._postCheckoutScrollTo = null;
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
