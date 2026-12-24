// Keyboard tab switching, as in a browser: Cmd+1…8 picks the strip entry at
// that position, Cmd+9 the last one, Cmd+Shift+[ / ] the previous / next one
// (wrapping), Cmd+Shift+T reopens the last closed tab or window, Cmd+, opens Settings. A split is one strip
// entry and lands on its focused pane. Cmd+Option+U switches the sidebar list
// to Activity and back, as Codex's sidebar bell does. Those are the defaults:
// the keys come from the shortcut table (lib/keybindings), and the person can
// change them.
import { actionFires, type ResolvedBindings } from "../../keybindings/core.ts";
import { strokeMatches, type KeyEventLike } from "../../keybindings/keyboard-event.ts";
import { topLevelTabs } from "../../browser/web-tab/web-page-management";
import { centerTabStripEntries, findCenterTabGroup, type CenterTabStripEntry } from "../center-tab-groups";
import type { CenterTabsState } from "../store/types";

type Strip = Pick<CenterTabsState, "tabs" | "groups" | "activeId">;

export type TabShortcut =
  | { action: "new-chat" }
  | { action: "new-private-chat" }
  | { action: "reopen-tab" }
  | { action: "small-window" }
  | { action: "open-settings" }
  | { action: "toggle-activity" }
  | { action: "next-tab" }
  | { action: "previous-tab" }
  | { action: "select-tab"; index: number };

function entryTabId(entry: CenterTabStripEntry): string {
  return entry.kind === "tab" ? entry.tabId : entry.group.focusedId;
}

function stripEntries(s: Strip): CenterTabStripEntry[] {
  return centerTabStripEntries({
    tabIds: topLevelTabs(s.tabs, s.groups).map((tab) => tab.id),
    groups: s.groups,
  });
}

/** The tab a switching shortcut activates, or null when it has nowhere to go. */
export function tabForShortcut(s: Strip, shortcut: TabShortcut): string | null {
  const entries = stripEntries(s);
  if (!entries.length) return null;
  if (shortcut.action === "select-tab") {
    // 9 is always the last tab, however many there are.
    const entry = shortcut.index >= 9 ? entries.at(-1) : entries[shortcut.index - 1];
    return entry ? entryTabId(entry) : null;
  }
  if (shortcut.action !== "next-tab" && shortcut.action !== "previous-tab") return null;
  const group = s.activeId ? findCenterTabGroup(s.groups, s.activeId) : undefined;
  const current = entries.findIndex((entry) => entry.kind === "group"
    ? entry.group.id === group?.id : entry.tabId === s.activeId);
  const step = shortcut.action === "next-tab" ? 1 : -1;
  const index = current < 0
    ? (step > 0 ? 0 : entries.length - 1)
    : (current + step + entries.length) % entries.length;
  const id = entryTabId(entries[index]);
  return id === s.activeId ? null : id;
}

/** The shared table's action for each tab shortcut. */
export const TAB_SHORTCUT_ACTIONS: Readonly<Record<string, TabShortcut>> = {
  "app.newChat": { action: "new-chat" },
  "app.newPrivateChat": { action: "new-private-chat" },
  "tabs.reopen": { action: "reopen-tab" },
  "tabs.smallWindow": { action: "small-window" },
  "app.openSettings": { action: "open-settings" },
  "app.toggleActivity": { action: "toggle-activity" },
  "tabs.next": { action: "next-tab" },
  "tabs.previous": { action: "previous-tab" },
  ...Object.fromEntries(Array.from({ length: 8 }, (_, i) => [`tabs.select${i + 1}`, { action: "select-tab", index: i + 1 }])),
  "tabs.selectLast": { action: "select-tab", index: 9 },
};

/** The tab shortcut a key press fires with `resolved`'s keys, or null. */
export function shortcutForKey(event: KeyEventLike, resolved: ResolvedBindings): TabShortcut | null {
  const test = (stroke: Parameters<typeof strokeMatches>[0]) => strokeMatches(stroke, event);
  for (const [id, shortcut] of Object.entries(TAB_SHORTCUT_ACTIONS)) {
    if (actionFires(resolved, id, test, null)) return shortcut;
  }
  return null;
}
