"use client";

import { useEffect, useId, useMemo, useRef, useState } from "react";
import { fileResponseMatchesOwner } from "@/lib/files/files-shared";
import type { SearchProblem } from "@/lib/files/search-problem";
import { wsRequest } from "@/lib/net/ws/ws-request";
import type { TextSearchOptions } from "./text-search-match";

export interface TextSearchFile { path: string; lines: { line: number; text: string }[] }

/** What the Worker answers to ``project_text_search``. ``incomplete`` says why
 *  files were left out: ``TIMEOUT``, ``UNREADABLE`` or ``TOO_LARGE``. */
interface TextSearchReply {
  files?: TextSearchFile[];
  count?: number;
  more?: boolean;
  incomplete?: string[];
  error_code?: string | null;
  error?: string | null;
}

export interface TextSearchAnswer {
  files: TextSearchFile[];
  count: number;
  more: boolean;
  incomplete: string[];
  problem: SearchProblem | null;
}

/** The Worker ends a search after 60 seconds and says so. */
const WAIT_MS = 90_000;
const TYPING_MS = 300;

/** Text search in the files of a project folder, run while ``active`` as a person types. */
export function useTextSearch({ projectId, folder, query, active, includeIgnored, options, refresh }: {
  projectId: string;
  /** Relative to the project, "" for all of it. */
  folder: string;
  query: string;
  active: boolean;
  includeIgnored: boolean;
  options: TextSearchOptions;
  /** Another value searches again. */
  refresh: number;
}): { answer: TextSearchAnswer | null; searching: boolean } {
  const { regex, matchCase } = options;
  const field = useId();
  const term = active && query.trim() ? query : "";
  const key = JSON.stringify([projectId, folder, term, regex, matchCase, includeIgnored, refresh]);
  const [held, setHeld] = useState<{ key: string; answer: TextSearchAnswer } | null>(null);
  const latest = useRef(0);
  useEffect(() => {
    if (!term) return;
    const mine = ++latest.current;
    const controller = new AbortController();
    const timer = setTimeout(() => {
      const payload = {
        project_id: projectId, path: folder, query: term, regex, match_case: matchCase,
        include_ignored: includeIgnored, search_scope: `text:${field}`,
      };
      const settle = (reply: TextSearchReply | null, failure?: string) => {
        if (mine !== latest.current || controller.signal.aborted) return;
        const code = reply ? reply.error_code : failure ? "FAILED" : "NO_REPLY";
        setHeld({ key, answer: {
          files: reply?.files ?? [], count: reply?.count ?? 0, more: !!reply?.more, incomplete: reply?.incomplete ?? [],
          problem: code ? { code, detail: reply?.error ?? failure } : null,
        } });
      };
      wsRequest<TextSearchReply>("project_text_search", payload, "project_text_search_result",
        data => fileResponseMatchesOwner(data as unknown as Record<string, unknown>, payload), WAIT_MS, { signal: controller.signal })
        .then(reply => settle(reply), (failure: unknown) => settle(null, String(failure)));
    }, TYPING_MS);
    return () => { clearTimeout(timer); controller.abort(); };
  }, [term, key, projectId, folder, regex, matchCase, includeIgnored, field]);
  // The lines found for the letters before stay until the new ones are here, dimmed by ``searching``.
  return useMemo(() => ({ answer: term ? held?.answer ?? null : null, searching: !!term && held?.key !== key }), [term, held, key]);
}
