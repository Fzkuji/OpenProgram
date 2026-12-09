"use client";

/** The saved Agents, shared by everything that names or pictures one. */
import { useEffect } from "react";
import { useQuery } from "@tanstack/react-query";

import type { Agent } from "@/components/agents/agent-types";
import { jsonFetch } from "@/lib/net/fetch-client";
import { sharedRead } from "@/lib/net/shared-get";
import { getQueryClient } from "@/lib/query-client";
import { useTranslation } from "@/lib/i18n";
import { writeCachedAgentSummaries } from "@/lib/session-store/session-ui-snapshot";

export const AGENTS_KEY = ["agents"] as const;

/** The saved Agents; callers that ask while a request is out share its answer
 *  (the Agents page and the shell's list both ask as the page opens). */
export function readAgents(): Promise<Agent[]> {
  return sharedRead("/api/agents", () =>
    jsonFetch<{ agents: Agent[] }>("/api/agents").then((data) => {
      writeCachedAgentSummaries(data.agents ?? []);
      return data.agents;
    }),
  );
}

export function useAgents() {
  return useQuery({
    queryKey: AGENTS_KEY,
    queryFn: readAgents,
  });
}

/** Tell the Worker the window's language: the built-in Agents nobody has
 *  changed are written in it, names and descriptions included. Built-ins
 *  install in English before any window has said which language it shows.
 *  The Worker's agents signal refreshes every list that names them.
 *  A component of its own, so a locale change re-renders only itself.
 *
 *  Nothing waits on it, so it goes once the page is idle, not among the
 *  reads a window opens with. */
export function BuiltinAgentLanguage(): null {
  const { locale } = useTranslation();
  useEffect(() => {
    const language = locale === "zh" ? "zh" : "en";
    const send = () => {
      jsonFetch("/api/agents/builtin-language", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ language }),
      }).catch((cause) => { console.warn("[agents] built-in language not set", cause); });
    };
    if (typeof requestIdleCallback === "function") {
      const id = requestIdleCallback(send, { timeout: 10_000 });
      return () => cancelIdleCallback(id);
    }
    const id = setTimeout(send, 2_000);
    return () => clearTimeout(id);
  }, [locale]);
  return null;
}

/** The Agents page's first read, started on hover or at idle; a list already
 *  read is not asked for again until the Worker says an Agent changed
 *  (lib/query-client.ts). A failure only warns. */
export function prefetchAgents(): Promise<void> {
  const client = getQueryClient();
  if (!client) return Promise.resolve();
  return client.prefetchQuery({ queryKey: AGENTS_KEY, queryFn: readAgents })
    .catch((cause) => { console.warn("[prefetch] agents", cause); });
}
