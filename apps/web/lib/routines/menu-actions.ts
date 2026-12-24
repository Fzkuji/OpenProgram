// What menus and the command palette do with routines. The module that talks
// to the Worker (routines.ts) loads with the first use, so the sidebar and
// the chat do not carry it.
import { showToast } from "@/lib/format-utils/toast";
import { translateText } from "@/lib/i18n";

function use(action: (routines: typeof import("./routines")) => void): void {
  import("./routines").then(action).catch(() => {
    showToast(translateText("Routines could not be loaded. Reload the page and try again.", "无法加载 routine 功能。请刷新页面后重试。"), { tone: "error" });
  });
}

/** Ask a conversation to write its work down as a routine. */
export const saveAsRoutine = (sessionId: string): void => use((routines) => routines.saveAsRoutine(sessionId));
export const openRoutines = (): void => use((routines) => routines.openRoutines());
export const showOnce = (): void => use((routines) => routines.showOnce());
