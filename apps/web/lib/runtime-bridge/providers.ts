import { agentSettingsMoved, requestAgentSettings } from "@/lib/agents/agent-settings-request";
import { adoptBranchIdentity, adoptStoredControls } from "@/lib/agents/branch-settings";
/** Reads the model settings of conversations into the store. */

import { useSessionStore, type AgentBadgeInfo } from "@/lib/session-store";
import { seedAntigravityPreset, writeSessionUiSnapshot } from "@/lib/session-store/session-ui-snapshot";

/* ===== Agent settings ============================================ */

/** Guards the one-shot retry below. */
let chatRetried = false;
/** Each conversation's newest settings request; callers that share it
 *  (``requestAgentSettings``) are equally current. */
const settingsReads = new Map<string, Promise<unknown>>();

/** ``written``: this page just wrote the settings, so a request that left
 *  before the write must not answer this read. */
export interface SettingsReadOptions {
  written?: boolean;
}

/** The branch a settings reply describes: the named one it answered for,
 *  else (an older server) the selected one. */
function settingsBranch(data: { branch_id?: unknown; active_branch_id?: unknown }): unknown {
  return typeof data.branch_id === "string" ? data.branch_id : data.active_branch_id;
}
function beginSettingsRead(sid: string) {
  const branchId = useSessionStore.getState().composerSettingsBySession[sid]?.active_branch_id ?? null;
  // The read names the pane's branch, so a pane on a branch that is not
  // selected reads its own model back (after a broadcast wiped it, too).
  const query = "?session_id=" + encodeURIComponent(sid) + (branchId ? "&branch_id=" + encodeURIComponent(branchId) : "");
  const request = requestAgentSettings(query) as Promise<AgentSettingsReply>;
  settingsReads.set(sid, request);
  const accept = (data: { branch_id?: unknown; active_branch_id?: unknown }) => settingsReads.get(sid) === request
    && (useSessionStore.getState().composerSettingsBySession[sid]?.active_branch_id ?? null) === branchId
    && (settingsBranch(data) === undefined || branchId === null || settingsBranch(data) === branchId);
  return { request, accept };
}

type AgentSettingsPayload = { chat?: AgentBadgeInfo; exec?: AgentBadgeInfo };

/** GET /api/agent_settings: the conversation's model slots, the branch the
 *  answer is for, and its stored composer controls. */
type AgentSettingsReply = {
  chat?: AgentBadgeInfo & Record<string, unknown>;
  exec?: AgentBadgeInfo & Record<string, unknown>;
  branch_id?: unknown;
  active_branch_id?: unknown;
  settings?: unknown;
  external_permission_preset?: unknown;
};

function adoptExternalPermissionPreset(data: AgentSettingsReply): void {
  if (!("external_permission_preset" in data)) return;
  const raw = data.external_permission_preset;
  seedAntigravityPreset(typeof raw === "string" && raw ? raw : null);
}

/** Keep one conversation's own model settings, for the composer of the pane
 *  that shows it; a slot without a provider and model hides its chip. */
function rememberSessionAgentSettings(key: string, settings: AgentSettingsPayload): void {
  const valid = (slot?: AgentBadgeInfo) => (slot?.provider && slot.model ? { ...slot } : undefined);
  useSessionStore.getState().setSessionAgentSettings(key, {
    chat: valid(settings.chat),
    exec: valid(settings.exec),
  });
}

function persistAgentSettingsUiSnapshot(sid: string, data: AgentSettingsReply): void {
  const chat = data.chat as { harness?: unknown; harness_agent?: unknown; provider?: unknown; model?: unknown } | undefined;
  if (!chat) return;
  writeSessionUiSnapshot(sid, {
    harness: typeof chat.harness === "string" && chat.harness ? chat.harness : null,
    harness_agent: typeof chat.harness_agent === "string" && chat.harness_agent ? chat.harness_agent : null,
    provider: typeof chat.provider === "string" && chat.provider ? chat.provider : null,
    model: typeof chat.model === "string" && chat.model ? chat.model : null,
  });
}

/** A side the reply leaves out keeps what is shown; one without a provider
 *  and model clears its chip (the model was disabled in Settings). */
function applyFocusedAgentSettings({ chat, exec }: AgentSettingsReply): void {
  const shown = (side?: AgentBadgeInfo) => side && (side.provider && side.model ? { ...side } : null);
  useSessionStore.getState().setAgentSettings({
    chat: shown(chat), exec: shown(exec), thinkingConfig: chat?.thinking,
  });

  // Retry once if chat provider is null but exec is set — the backend
  // may still be initializing providers on first request after restart.
  const now = useSessionStore.getState().agentSettings;
  if (!(chat ?? now.chat)?.provider && (exec ?? now.exec)?.provider && !chatRetried) {
    chatRetried = true;
    setTimeout(() => {
      chatRetried = false;
      loadAgentSettings();
    }, 2000);
  }
}

/** Apply an ``agent_settings`` snapshot delivered inline inside ``session_loaded``,
 *  avoiding a follow-up HTTP GET /api/agent_settings round-trip. */
export function applySessionAgentSettingsSnapshot(
  sessionId: string,
  data: AgentSettingsReply,
  options?: { updateFocused?: boolean },
): void {
  // Supersede any older in-flight HTTP read so a slow response cannot overwrite this snapshot.
  settingsReads.set(sessionId, Promise.resolve(data));
  adoptBranchIdentity(
    sessionId,
    useSessionStore.getState().composerSettingsBySession[sessionId]?.active_branch_id ?? null,
    settingsBranch(data),
  );
  adoptStoredControls(sessionId, data.settings);
  adoptExternalPermissionPreset(data);
  rememberSessionAgentSettings(sessionId, data);
  persistAgentSettingsUiSnapshot(sessionId, data);
  if (options?.updateFocused) {
    const focused = useSessionStore.getState().currentSessionId;
    if (!focused || sessionId === focused) {
      applyFocusedAgentSettings(data);
    }
  }
}

/** Model settings of one conversation that is not (necessarily) focused —
 *  a split pane's. Only that conversation's entry changes. */
export async function loadSessionAgentSettings(sessionId: string, options: SettingsReadOptions = {}): Promise<void> {
  try {
    if (options.written) agentSettingsMoved();
    const { request, accept } = beginSettingsRead(sessionId);
    const data = await request;
    if (accept(data)) {
      adoptBranchIdentity(sessionId, useSessionStore.getState().composerSettingsBySession[sessionId]?.active_branch_id ?? null, settingsBranch(data));
      adoptStoredControls(sessionId, data.settings);
      adoptExternalPermissionPreset(data);
      rememberSessionAgentSettings(sessionId, data);
      persistAgentSettingsUiSnapshot(sessionId, data);
    }
  } catch {
    /* the pane keeps what it had */
  }
}

/** ``agent_settings_changed``: a model pick on some conversation's selected
 *  branch, or models enabled or disabled in Settings. The frame does not say
 *  which conversation it is about, so no chip takes its model: every chip
 *  keeps what it shows until its own read lands — the focused conversation's
 *  here, each other shown pane's when the epoch moves. */
export function agentSettingsChanged(): Promise<void> {
  useSessionStore.getState().markSessionAgentSettingsStale();
  return loadAgentSettings({ written: true });
}

export async function loadAgentSettings(options: SettingsReadOptions = {}): Promise<void> {
  let newSettings: AgentSettingsReply;
  try {
    if (options.written) agentSettingsMoved();
    const st = useSessionStore.getState();
    // Unsent Agent tabs must not create a default-Agent session through
    // the legacy settings endpoint before their explicit first message.
    const pendingAgent = st.activeChatKey && st.composerSettingsBySession[st.activeChatKey]?.agentInvocation;
    const sid = pendingAgent ? null : (
      st.currentSessionId
      ?? (st.activeChatKey && st.activeChatKey !== "__new__" ? st.activeChatKey : null));
    const read = sid ? beginSettingsRead(sid) : null;
    newSettings = await (read ? read.request : requestAgentSettings() as Promise<AgentSettingsReply>);
    if (read && !read.accept(newSettings)) return;
    if (sid) adoptBranchIdentity(sid, useSessionStore.getState().composerSettingsBySession[sid]?.active_branch_id ?? null, settingsBranch(newSettings));
    if (sid) adoptStoredControls(sid, newSettings.settings);
    adoptExternalPermissionPreset(newSettings);
    if (sid) {
      rememberSessionAgentSettings(sid, newSettings);
      persistAgentSettingsUiSnapshot(sid, newSettings);
    }
    const focused = useSessionStore.getState().currentSessionId;
    if (sid && focused && sid !== focused) return;
  } catch {
    return;
  }
  applyFocusedAgentSettings(newSettings);
}
