"use client";

/**
 * This composer's model settings (chat model, Fast, effort levels).
 *
 * Each conversation keeps its own entry in `agentSettingsBySession`, so two
 * split panes show and change their own models. The focused conversation
 * also feeds the global `agentSettings` (the WS frames and older callers
 * write there); it answers only while the conversation's own entry has not
 * arrived yet, or for a draft that has none.
 *
 * The entry belongs to the branch the pane shows and to that branch's Agent.
 * A pane that is not focused reads it again when either changes (a branch
 * switch, an Agent switch from another window) or when some conversation's
 * model changed without saying which, so its model chip never keeps the
 * previous branch's model and never blanks while the read is in flight.
 */
import { useEffect, useMemo } from "react";

import { useBoundChat } from "@/components/chat/top-bar/bound-chat";
import { settingsReadNeeded, settingsShownFor } from "@/lib/agents/agent-settings-read";
import { harnessProvider } from "@/lib/models/harnesses";
import { loadSessionAgentSettings } from "@/lib/runtime-bridge/providers";
import { useSessionStore, type AgentSettingsState } from "@/lib/session-store";
import { readSessionUiSnapshot } from "@/lib/session-store/session-ui-snapshot";

const EMPTY: AgentSettingsState = {};

/** What each conversation's entry was last read for (``settingsShownFor``). */
const readFor = new Map<string, string>();

export function useSessionAgentSettings(): AgentSettingsState {
  const { sessionId, chatKey } = useBoundChat();
  const key = sessionId ?? chatKey;
  const focused = useSessionStore((s) => !key || key === (s.activeChatKey ?? s.currentSessionId));
  const hasEntry = useSessionStore((s) => !!(key && s.agentSettingsBySession[key]));
  const convHarness = useSessionStore((s) => (sessionId ? s.conversations[sessionId]?.harness ?? null : null));
  const convModel = useSessionStore((s) => (sessionId ? s.conversations[sessionId]?.model ?? null : null));
  const snapshot = sessionId && !hasEntry ? readSessionUiSnapshot(sessionId) : null;
  const rawSettings = useSessionStore((s) => {
    const own = key ? s.agentSettingsBySession[key] : undefined;
    if (own) return own;
    const isFocused = !key || key === (s.activeChatKey ?? s.currentSessionId);
    if (!isFocused && sessionId) return EMPTY;
    if (sessionId) {
      if (convHarness || snapshot?.harness || snapshot?.provider) return EMPTY;
      if (s.agentSettings?.chat?.harness) return EMPTY;
      if (!s.conversations[sessionId]) return EMPTY;
    }
    return s.agentSettings;
  });
  const settings = useMemo(() => {
    if (hasEntry || !sessionId) return rawSettings;
    const effectiveHarness = convHarness ?? snapshot?.harness ?? null;
    const effectiveProvider = effectiveHarness
      ? harnessProvider(effectiveHarness)
      : (snapshot?.provider ?? null);
    const effectiveModel = convModel ?? snapshot?.model ?? null;
    const effectiveHarnessAgent = snapshot?.harness_agent ?? undefined;
    if (effectiveHarness || (effectiveProvider && effectiveModel)) {
      return {
        chat: {
          harness: effectiveHarness ?? undefined,
          harness_agent: effectiveHarnessAgent,
          provider: effectiveProvider ?? undefined,
          model: effectiveModel ?? undefined,
          session_id: sessionId,
        },
      } satisfies AgentSettingsState;
    }
    return rawSettings;
  }, [hasEntry, sessionId, convHarness, convModel, snapshot, rawSettings]);
  const branchId = useSessionStore((s) => (sessionId ? s.composerSettingsBySession[sessionId]?.active_branch_id ?? null : null));
  const agentId = useSessionStore((s) => (sessionId ? s.conversations[sessionId]?.agent_id ?? null : null));
  // Only an unfocused pane reads again when the epoch moves; a focused one
  // follows the focused reads, so the epoch is no reason to render it (each
  // model or effort change moves it, and the composer re-rendered for it).
  const epoch = useSessionStore((s) => (focused ? null : s.agentSettingsEpoch));
  const shownFor = settingsShownFor(branchId, agentId, epoch ?? useSessionStore.getState().agentSettingsEpoch);
  useEffect(() => {
    if (!sessionId) return;
    const needed = settingsReadNeeded(sessionId, focused, hasEntry, shownFor, readFor.get(sessionId));
    // A focused pane's entry is refreshed by the focused reads; an entry
    // first seen here was read for what the pane shows now.
    readFor.set(sessionId, shownFor);
    if (needed) void loadSessionAgentSettings(sessionId);
  }, [sessionId, focused, hasEntry, shownFor]);
  return settings;
}

/** True once the composer's controls row has authoritative or cached state
 *  for this conversation; false only on cold first open of an uncached saved session. */
export function useSessionComposerSettled(): boolean {
  const { sessionId, chatKey } = useBoundChat();
  const key = sessionId ?? chatKey;
  return useSessionStore((s) => {
    if (!sessionId) return true;
    if (key && s.agentSettingsBySession[key]) return true;
    if (s.conversations[sessionId]) return true;
    return !!readSessionUiSnapshot(sessionId);
  });
}
