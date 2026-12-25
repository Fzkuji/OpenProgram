/**
 * URL query-parameter helpers for History (`/history`, `/chats`, `/projects`, `/memory`).
 * Keeps `?project=<id>&tab=<tab>` synchronized across reloads and shared links.
 */
export type ProjectTab = "chats" | "board" | "workbenches" | "memory" | "settings" | "info";

export const PROJECT_TABS: readonly ProjectTab[] = [
  "chats",
  "board",
  "workbenches",
  "memory",
  "settings",
  "info",
];

export function parseProjectTab(value: string | null | undefined): ProjectTab | null {
  return PROJECT_TABS.find((tab) => tab === value) ?? null;
}

export function tabFromPath(pathname: string): ProjectTab {
  return pathname.startsWith("/memory") ? "memory" : "chats";
}

export function tabFromLocation(pathname: string, search: string): ProjectTab {
  const params = new URLSearchParams(search);
  return parseProjectTab(params.get("tab")) ?? tabFromPath(pathname);
}

export function projectFromLocation(search: string): string | null {
  const value = new URLSearchParams(search).get("project");
  return value && value.trim() ? value : null;
}

export function buildHistoryUrl(
  pathname: string,
  currentSearch: string,
  state: { projectId?: string | null; tab?: ProjectTab | null },
): string {
  const params = new URLSearchParams(currentSearch);
  if (state.projectId) params.set("project", state.projectId);
  else if (state.projectId === null) params.delete("project");
  if (state.tab) params.set("tab", state.tab);
  const query = params.toString();
  return query ? `${pathname}?${query}` : pathname;
}

/** Tabs whose main workspace actively consumes the header search input. */
export function tabSupportsSearch(tab: ProjectTab): boolean {
  return tab === "chats" || tab === "board" || tab === "workbenches" || tab === "memory";
}
