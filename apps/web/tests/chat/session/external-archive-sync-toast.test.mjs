import assert from "node:assert/strict";
import test from "node:test";
import { existsSync } from "node:fs";
import { registerHooks } from "node:module";
import { fileURLToPath } from "node:url";

const rootURL = new URL("../../../", import.meta.url);
const toasts = [];

registerHooks({
  resolve(specifier, context, next) {
    const mocks = {
      "@/lib/format-utils/toast":
        "export const showToast = (message, opts) => globalThis.__testToasts.push({ message, opts }); export const dismissToast = () => {};",
      "@/lib/i18n":
        "export const translateText = (en) => en; export const getLocale = () => 'en';",
      "@/lib/runtime-bridge/session/session-store":
        "export const useSessionStore = { getState: () => ({ composerSettingsBySession: {}, runningTasks: {} }) };",
      "@/lib/runtime-bridge/session/unread":
        "export const unreadOnScreen = () => false;",
      "@/lib/runtime-bridge/session/branch-sync":
        "export const handleBranchRenamed = () => {};",
      "@/lib/runtime-bridge/session/status-bar":
        "export const refreshChannelBadge = () => {}; export const refreshStatusSource = () => {};",
      "@/lib/runtime-bridge/session/running-task-store":
        "export const handleRunningTaskClear = () => {}; export const handleRunningTaskUpdate = () => {}; export const handleRunningTaskWaiting = () => {};",
      "@/lib/runtime-bridge/session/load-session":
        "export const loadSession = () => {};",
      "@/lib/runtime-bridge/session/open-tabs":
        "export const handleOpenTabs = () => {}; export const handleOpenTabsAck = () => {};",
      "@/lib/runtime-bridge/session/workspace-sync":
        "export const handleSessionsList = () => {}; export const handleSessionsListDelta = () => {};",
      "@/lib/tabs/navigation/open-session":
        "export const forgetSessionAndRefocus = () => {};",
    };
    if (mocks[specifier]) {
      return { url: "data:text/javascript," + encodeURIComponent(mocks[specifier]), shortCircuit: true };
    }
    const base = specifier.startsWith("@/")
      ? new URL(specifier.slice(2), rootURL).href
      : specifier.startsWith(".") && !/\.[a-z]+$/i.test(specifier)
        ? new URL(specifier, context.parentURL).href
        : null;
    if (base) {
      for (const suffix of [".ts", ".tsx", "/index.ts"]) {
        if (existsSync(fileURLToPath(base + suffix))) {
          return { url: base + suffix, shortCircuit: true };
        }
      }
    }
    return next(specifier, context);
  },
});

globalThis.__testToasts = toasts;

const { handleArchiveSyncState } = await import("../../../lib/net/ws/frames/session-list.ts");

test("archive_sync_state shows an info toast when it is deferred and a warning when it failed", () => {
  toasts.length = 0;

  handleArchiveSyncState({ session_id: "s-1", desired: true, status: "deferred" });
  assert.equal(toasts.length, 1);
  assert.equal(toasts[0].opts.tone, "info");
  assert.match(toasts[0].message, /Archived locally/);

  handleArchiveSyncState({ session_id: "s-1", desired: false, status: "deferred" });
  assert.equal(toasts.length, 2);
  assert.equal(toasts[1].opts.tone, "info");
  assert.match(toasts[1].message, /Unarchived locally/);

  handleArchiveSyncState({ session_id: "s-1", desired: false, status: "failed" });
  assert.equal(toasts.length, 3);
  assert.equal(toasts[2].opts.tone, "warn");

  handleArchiveSyncState({ session_id: "s-1", desired: false, status: "synced" });
  handleArchiveSyncState({ session_id: "s-1", desired: true, status: "unsupported" });
  handleArchiveSyncState({ session_id: "s-1", desired: true, status: "pending" });
  assert.equal(toasts.length, 3);
});
