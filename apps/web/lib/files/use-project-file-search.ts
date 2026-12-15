"use client";
import { useEffect, useRef, useState } from "react";
import { fileResponseMatchesOwner } from "@/lib/files/drafts/file-state-shared";
import { wsRequest } from "@/lib/net/ws/ws-request";

interface SearchPage { results?: { path?: string; name: string; type: string }[]; error_code?: string | null }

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
 *  search answers LIMIT_EXCEEDED; a typed path can still be used then.
 *  With ``folders`` it finds folders too, each path ending in "/". */
export function useProjectFileSearch(projectId: string | null | undefined, query: string, enabled = true, { folders = false }: { folders?: boolean } = {}) {
  const [results, setResults] = useState<string[]>([]);
  const [error, setError] = useState<string | null>(null);
  const generation = useRef(0);
  useEffect(() => {
    if (!enabled || !projectId) return;
    const term = query.trim();
    const mine = ++generation.current;
    if (!term) return;
    const timer = setTimeout(() => {
      const payload = { project_id: projectId, path: "", query: term, mode: "fuzzy", type: folders ? "all" : "file", page_size: 40 };
      void wsRequest<SearchPage>("project_file_search", payload, "project_file_search_result",
        (data) => fileResponseMatchesOwner(data as unknown as Record<string, unknown>, payload), 8000)
        .then((page) => {
          if (mine !== generation.current) return;
          setError(page?.error_code ?? (page ? null : "NO_REPLY"));
          setResults((page?.results ?? [])
            .filter((row) => row.type === "file" || (folders && row.type === "dir"))
            .map((row) => row.type === "dir" ? `${(row.path ?? row.name).replace(/\/+$/, "")}/` : row.path ?? row.name));
        })
        .catch((failure: unknown) => { if (mine === generation.current) setError(String(failure)); });
    }, 150);
    return () => clearTimeout(timer);
  }, [enabled, query, projectId, folders]);
  // What an empty query shows is nothing, whatever the last search found.
  const searching = enabled && query.trim().length > 0;
  const shownResults = searching ? results : [];
  const typed = typedProjectPath(query) ?? (folders ? typedFolderPath(query) : null);
  return {
    searching,
    results: shownResults,
    error: searching ? error : null,
    offerPath: typed && !shownResults.includes(typed) ? typed : null,
  };
}
