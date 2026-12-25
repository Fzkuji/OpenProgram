import assert from "node:assert/strict";
import { test } from "node:test";

import { installLoader } from "../_support/load.mjs";

installLoader();
const storage = new Map();
globalThis.window = { addEventListener() {}, dispatchEvent() {} };
globalThis.localStorage = {
  getItem: (key) => storage.get(key) ?? null,
  setItem: (key, value) => storage.set(key, value),
  removeItem: (key) => storage.delete(key),
};
const { useCenterTabs } = await import("@/lib/tabs/center-tabs-store");
const { labelOf } = await import("@/components/center-tabs/strip/tab-label");

test("each further shell opens a terminal tab of its own beside the first one", () => {
  const state = () => useCenterTabs.getState();
  useCenterTabs.setState({ tabs: [], activeId: null, groups: [], splitWebTabId: null });
  state().openBuiltinTab("terminal");
  state().openShellTab({ id: "git-bash", label: "Git Bash" });
  state().openShellTab({ id: "git-bash", label: "Git Bash" });
  const tabs = state().tabs;
  assert.equal(tabs.length, 3);
  assert.equal(new Set(tabs.map((tab) => tab.id)).size, 3);
  assert.deepEqual(tabs.map((tab) => tab.terminalShell), [undefined, "git-bash", "git-bash"]);
  assert.match(tabs[1].terminalTab, /^[a-z0-9-]{1,64}$/, "the native host accepts the name");
  assert.deepEqual(tabs.map((tab) => labelOf(tab, (key) => key, (en) => en)), ["Terminal", "Git Bash", "Git Bash"]);
});
