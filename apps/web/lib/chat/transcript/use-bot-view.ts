"use client";

import { useCallback, useEffect, useMemo, useSyncExternalStore } from "react";
import { useQueryClient } from "@tanstack/react-query";
import type { Agent } from "@/components/agents/agent-types";
import { AGENTS_KEY, readAgents, useAgents } from "@/lib/agents/agents-query";
import { conversationAgentId } from "@/lib/agents/settle-agent-invocation";
import { selectViewRows, useSessionStore } from "@/lib/session-store";
import { selectRowStructure } from "@/lib/chat/history/row-structure";
import { timeBreakSignature, timeBreaks } from "./bot-view";

/** The saved Agent a conversation runs with: a draft's pick, its own, else the default. */
export function useConversationAgent(sessionId: string | null, chatKey: string | null) {
  const own = useSessionStore((state) => conversationAgentId(state, sessionId, chatKey));
  const { data: agents } = useAgents();
  const id = own ?? agents?.find((agent) => agent.default)?.id ?? "main";
  return agents?.find((agent) => agent.id === id);
}

/** Whether this conversation belongs to an always-on Agent. */
export function useBotView(sessionId: string | null): boolean {
  const own = useSessionStore((state) => conversationAgentId(state, sessionId, null));
  const queryClient = useQueryClient();
  const subscribe = useCallback(
    (onStoreChange: () => void) =>
      queryClient.getQueryCache().subscribe((event) => {
        if (event?.query?.queryKey?.[0] === AGENTS_KEY[0]) onStoreChange();
      }),
    [queryClient],
  );
  const enabled = useSyncExternalStore(
    subscribe,
    () => {
      const agents = queryClient.getQueryData<Agent[]>(AGENTS_KEY);
      if (!agents) return false;
      const id = own ?? agents.find((agent) => agent.default)?.id ?? "main";
      return !!agents.find((agent) => agent.id === id)?.always_on?.enabled;
    },
    () => false,
  );
  useEffect(() => {
    if (queryClient.getQueryData(AGENTS_KEY) === undefined) {
      void queryClient.prefetchQuery({ queryKey: AGENTS_KEY, queryFn: readAgents }).catch(() => {});
    }
  }, [queryClient]);
  return enabled;
}

const NO_LABELS = new Map<string, number>();

/** Only a bot view and its transition need timeline labels. Both the main
 *  transcript and split panes observe their own structural changes. */
export function useBotTimeLabels(view: string | null, ids: readonly string[], active: boolean) {
  const selectTimes = useMemo(() => active && view
    ? selectRowStructure(view, timeBreakSignature)
    : () => "", [active, view]);
  const signature = useSessionStore(selectTimes);
  return useMemo(() => {
    if (!active || !view) return NO_LABELS;
    void signature;
    const rows = selectViewRows(view)(useSessionStore.getState());
    return timeBreaks(ids.flatMap((id) => rows[id] ? [rows[id]] : []));
  }, [active, view, ids, signature]);
}
