/** The projects by id and name, for the lists that say who uses a collection. */
import { useEffect, useState } from "react";

import { isAbort, lastKept, readUntilAnswered } from "@/lib/abilities/kept-read";
import { HISTORY_PROJECTS_KEY, readHistoryProjects } from "@/lib/projects/history-projects";

type Named = { id: string; name: string; is_default?: boolean };

export function useProjectNames(): Named[] {
  const [projects, setProjects] = useState<Named[]>(() => lastKept<Named[]>(HISTORY_PROJECTS_KEY) ?? []);
  useEffect(() => {
    const abort = new AbortController();
    readUntilAnswered(HISTORY_PROJECTS_KEY, () => readHistoryProjects<Named>(), abort.signal)
      .then(setProjects, (cause) => { if (!isAbort(cause)) console.warn("[knowledge] project list read failed", cause); });
    return () => abort.abort();
  }, []);
  return projects;
}
