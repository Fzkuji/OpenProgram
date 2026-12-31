// Desktop bridge terminals responsibilities.
import "@/lib/net/ws/ws-events";
import { type DesktopBridge } from "./bridge-api";
import { installTerminalResourceBridge, useTerminalResources } from "../terminal-resources";
import { workbenchTerminalPrefix } from "@/lib/workbench/live-cards";

// Loaded by the normal Desktop bridge even before Resources is opened.
installTerminalResourceBridge();

export function desktopTerminalId(
  bridge: Pick<DesktopBridge, "windowId">,
  preset: "shell" | "claude",
  /** A further shell tab's own name (CenterTab.terminalTab). */
  tab?: string,
): string {
  return `terminal:${bridge.windowId}:${preset}${tab ? `:${tab}` : ""}`;
}

/** Further shell tabs seen open, so that closing one is noticed. */
const shellTabs = new Set<string>();
/** The id prefix of the terminals of each board seen open in a tab. */
const boards = new Set<string>();

/** The running terminals of one board. */
export function workbenchTerminals(prefix: string): string[] {
  return Object.values(useTerminalResources.getState().rows)
    .filter((row) => row.terminal_id.startsWith(prefix) && (row.status === "running" || row.status === "starting"))
    .map((row) => row.terminal_id);
}

interface TabPage { kind: string; projectId?: string; path?: string }

/** Terminal processes follow tab lifetime, not component lifetime. Switching
 *  tabs unmounts inactive panes, so stopping from TerminalPage cleanup would
 *  terminate a still-open terminal. Store reconciliation stops only the
 *  terminals whose own tab has actually been closed, and drops their text. */
export function destroyStaleTerminals(
  bridge: DesktopBridge,
  tabs: ReadonlyArray<TabPage & { page?: string; terminalTab?: string; terminalId?: string; pageHistory?: { entries: readonly TabPage[] } }>,
): void {
  const api = bridge.terminal;
  if (!api) return;
  const close = (id: string) => {
    api.stop(id);
    api.forget?.(id);
  };
  const open = new Set(tabs
    .filter((tab) => tab.kind === "builtin" && tab.page === "terminal" && tab.terminalTab)
    .map((tab) => desktopTerminalId(bridge, "shell", tab.terminalTab)));
  for (const id of shellTabs) {
    if (open.has(id)) continue;
    shellTabs.delete(id);
    close(id);
  }
  for (const id of open) shellTabs.add(id);
  // A board's terminals end once no tab holds the board, also not as a page
  // to go back to, unless a terminal tab shows one.
  const openBoards = new Set(tabs
    .flatMap((tab): TabPage[] => [tab, ...(tab.pageHistory?.entries ?? [])])
    .filter((tab) => tab.kind === "file" && tab.path?.toLowerCase().endsWith(".canvas"))
    .map((tab) => workbenchTerminalPrefix(bridge.windowId, tab.projectId || "", tab.path!)));
  for (const prefix of boards) {
    if (openBoards.has(prefix)) continue;
    const shown = new Set(tabs.map((tab) => tab.terminalId).filter((id) => id?.startsWith(prefix)));
    for (const id of workbenchTerminals(prefix)) if (!shown.has(id)) api.stop(id);
    if (!shown.size) boards.delete(prefix);
  }
  for (const prefix of openBoards) boards.add(prefix);
  for (const preset of ["shell", "claude"] as const) {
    const page = preset === "shell" ? "terminal" : "claude";
    const alive = tabs.some((tab) => tab.kind === "builtin" && tab.page === page && !tab.terminalTab);
    if (!alive) close(desktopTerminalId(bridge, preset));
  }
}
