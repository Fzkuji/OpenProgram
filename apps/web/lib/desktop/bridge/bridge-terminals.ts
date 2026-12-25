// Desktop bridge terminals responsibilities.
import "@/lib/net/ws/ws-events";
import { type DesktopBridge } from "./bridge-api";
import { installTerminalResourceBridge } from "../terminal-resources";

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

/** Terminal processes follow tab lifetime, not component lifetime. Switching
 *  tabs unmounts inactive panes, so stopping from TerminalPage cleanup would
 *  terminate a still-open terminal. Store reconciliation stops only the
 *  terminals whose own tab has actually been closed, and drops their text. */
export function destroyStaleTerminals(
  bridge: DesktopBridge,
  tabs: ReadonlyArray<{ kind: string; page?: string; terminalTab?: string }>,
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
  for (const preset of ["shell", "claude"] as const) {
    const page = preset === "shell" ? "terminal" : "claude";
    const alive = tabs.some((tab) => tab.kind === "builtin" && tab.page === page && !tab.terminalTab);
    if (!alive) close(desktopTerminalId(bridge, preset));
  }
}
