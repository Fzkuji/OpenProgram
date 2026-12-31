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

test("archive_sync_state says once per app what an archive waits for, and warns when it was given up", () => {
  toasts.length = 0;
  const said = (data) => {
    handleArchiveSyncState({ session_id: "s-1", desired: true, app: "Claude", ...data });
    return toasts.at(-1);
  };
  const closed = said({ status: "waiting", until: "app_closed" });
  assert.equal(closed.message, "Archived here. Claude follows once Claude is closed.");
  assert.equal(closed.opts.tone, "info");
  assert.equal(said({ session_id: "s-2", status: "waiting", until: "app_closed" }).opts.key, closed.opts.key);
  assert.match(said({ status: "waiting", until: "app_open", app: "Antigravity", desired: false }).message,
    /^Unarchived here.*once Antigravity is open/);
  assert.match(said({ status: "waiting", until: "reply_over" }).message, /done with this conversation/);
  assert.equal(said({ status: "failed" }).opts.tone, "warn");
  assert.equal(toasts.length, 5);
  said({ status: "synced" });
  assert.equal(toasts.length, 5);
});
