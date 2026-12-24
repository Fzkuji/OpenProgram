"use client";
import { useEffect, useId, useMemo, useRef, useState } from "react";
import { fileResponseMatchesOwner } from "@/lib/files/drafts/file-state-shared";
import { wsRequest } from "@/lib/net/ws/ws-request";
import type { SearchProblem } from "@/lib/files/search-problem";

interface SearchPage { results?: { path?: string; name: string; type: string }[]; error_code?: string | null; error?: string | null }

/** A folder of 200,000 files takes the Worker several seconds. */
export const FILE_SEARCH_WAIT_MS = 60_000;

/** A file path a person typed, when it can be used as it is: relative,
 *  with an extension, never climbing out of the project. */
export function typedProjectPath(query: string): string | null {
  const path = query.trim().replace(/^\.\//, "");
  return /\.[A-Za-z0-9]+$/.test(path) && !path.startsWith("/") && !path.split("/").includes("..") ? path : null;
}

/** A folder path a person typed, ending in "/": relative and inside the project. */
export function typedFolderPath(query: string): string | null {
  const path = query.trim().replace(/^\.\//, "");
  return /[^/]\/$/.test(path) && !path.startsWith("/") && !path.split("/").includes("..") ? path : null;
}

/** Fuzzy file search in a project as a person types. A project too big to
 *  search has a ``problem``; a typed path can still be used then.
 *  With ``folders`` it finds folders too, each path ending in "/". */
export function useProjectFileSearch(projectId: string | null | undefined, query: string, enabled = true, { folders = false }: { folders?: boolean } = {}) {
  const [answer, setAnswer] = useState<{ projectId: string; term: string; results: string[]; problem: SearchProblem | null } | null>(null);
  const field = useId();
  const generation = useRef(0);
  useEffect(() => {
    if (!enabled || !projectId) return;
    const term = query.trim();
    const mine = ++generation.current;
    if (!term) return;
    const timer = setTimeout(() => {
      const payload = { project_id: projectId, path: "", query: term, mode: "fuzzy", type: folders ? "all" : "file", page_size: 40,
        search_scope: `files:${field}` };
      void wsRequest<SearchPage>("project_file_search", payload, "project_file_search_result",
        (data) => fileResponseMatchesOwner(data as unknown as Record<string, unknown>, payload), FILE_SEARCH_WAIT_MS)
        .then((page) => {
          if (mine !== generation.current) return;
          const code = page ? page.error_code : "NO_REPLY";
          setAnswer({ projectId, term, problem: code ? { code, detail: page?.error } : null, results: (page?.results ?? [])
            .filter((row) => row.type === "file" || (folders && row.type === "dir"))
            .map((row) => row.type === "dir" ? `${(row.path ?? row.name).replace(/\/+$/, "")}/` : row.path ?? row.name) });
        })
        .catch((failure: unknown) => {
          if (mine === generation.current) setAnswer({ projectId, term, results: [], problem: { code: "FAILED", detail: String(failure) } });
        });
    }, 150);
    return () => clearTimeout(timer);
  }, [enabled, query, projectId, folders, field]);
  // What an empty query shows is nothing, whatever the last search found.
  const term = enabled ? query.trim() : "";
  const inProject = answer?.projectId === projectId ? answer : null;
  const current = !!term && inProject?.term === term ? inProject : null;
  // The rows of the letters before stay until those of the last one are here.
  const shownResults = useMemo(() => (term ? inProject?.results ?? [] : []), [term, inProject]);
  const typed = typedProjectPath(query) ?? (folders ? typedFolderPath(query) : null);
  return {
    /** The answer to what is typed is not here yet; ``results`` are those of an earlier query. */
    searching: !!term && !current,
    /** It is here, and names nothing. */
    empty: !!current && !current.problem && !current.results.length,
    results: shownResults,
    problem: current?.problem ?? null,
    offerPath: typed && !shownResults.includes(typed) ? typed : null,
  };
}
