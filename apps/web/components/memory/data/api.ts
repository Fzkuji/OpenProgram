import { createContext, useCallback, useContext } from "react";

/** The project whose memory this page shows; null means the personal one
 *  (the home project's). The server serves it for `?project=<id>`. */
export const MemoryProjectContext = createContext<string | null>(null);

/** Optional Agent memory space (`?agent=<id>`). */
export const MemoryAgentContext = createContext<string | null>(null);

export function memoryUrl(
  path: string,
  projectId: string | null | undefined,
  agentId?: string | null,
): string {
  const sep = path.includes("?") ? "&" : "?";
  if (agentId) {
    return `${path}${sep}agent=${encodeURIComponent(agentId)}`;
  }
  if (!projectId || projectId === "default") return path;
  return `${path}${sep}project=${encodeURIComponent(projectId)}`;
}

/** `memoryUrl` bound to the project or agent space of the surrounding memory page. */
export function useMemoryUrl(): (path: string) => string {
  const projectId = useContext(MemoryProjectContext);
  const agentId = useContext(MemoryAgentContext);
  return useCallback((path: string) => memoryUrl(path, projectId, agentId), [projectId, agentId]);
}
