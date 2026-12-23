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
        "export const showToast = (message, opts) => globalThis.__testToasts.push({ message, opts });",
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

const { handleSessionUpdated } = await import("../../../lib/net/ws/frames/session-list.ts");
const { useSessionStore } = await import("../../../lib/session-store/index.ts");
useSessionStore.getState().upsertConversation({ id: "s-1", title: "Demo", archived: false });

test("handleSessionUpdated shows info toast on deferred archive/unarchive and warn on failed", () => {
  toasts.length = 0;

  handleSessionUpdated({
    id: "s-1",
    archived: true,
    external_archive_sync: { desired: true, status: "deferred" },
  });
  assert.equal(toasts.length, 1);
  assert.equal(toasts[0].opts.tone, "info");
  assert.match(toasts[0].message, /Archived locally/);

  handleSessionUpdated({
    id: "s-1",
    archived: false,
    external_archive_sync: { desired: false, status: "deferred" },
  });
  assert.equal(toasts.length, 2);
  assert.equal(toasts[1].opts.tone, "info");
  assert.match(toasts[1].message, /Unarchived locally/);

  handleSessionUpdated({
    id: "s-1",
    external_archive_sync: { desired: false, status: "failed" },
  });
  assert.equal(toasts.length, 3);
  assert.equal(toasts[2].opts.tone, "warn");

  handleSessionUpdated({ id: "s-1", external_archive_sync: { desired: false, status: "synced" } });
  handleSessionUpdated({ id: "s-1", external_archive_sync: { desired: true, status: "unsupported" } });
  handleSessionUpdated({ id: "s-1", external_archive_sync: { desired: true, status: "pending" } });
  assert.equal(toasts.length, 3);
});
