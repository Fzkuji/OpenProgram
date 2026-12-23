import assert from "node:assert/strict";
import { test } from "node:test";
import { installLoader } from "../../_support/load.mjs";
import { installDom } from "../../_support/dom.mjs";

installLoader();
const window = installDom({ pathname: "/chat" });
const { useSessionStore, snapshotSessionTransfer } = await import("../../../lib/session-store/index.ts");
const { branchSettingsPatch, settingOrigin } = await import("../../../lib/session-store/branch-settings.ts");
const drafts = await import("../../../lib/chat/send/session-draft-persistence.ts");
const key = drafts.sessionDraftStorageKey();
const sid = "local_00000000-0000-4000-8000-000000000000";
const persisted = () => JSON.parse(localStorage.getItem(key));
const state = () => useSessionStore.getState();
const web = { values: { web_search: false }, sources: { web_search: "branch" }, inherited: { web_search: true } };
const resolved = {
  ...web,
  values: { ...web.values, model: "model-a", permission_rules: Array(50).fill("server policy") },
  sources: { ...web.sources, model: "project" },
  inherited: { ...web.inherited, model: "model-b" },
};

test("the one-second checkpoint and final write both keep the draft without copying the branch response", (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  state().setComposerSettings(branchSettingsPatch({}, "branch-a", { resolved }), sid);
  const writes = [];
  const write = localStorage.setItem;
  t.mock.method(localStorage, "setItem", (k, value) => {
    if (k === key) writes.push(value);
    write.call(localStorage, k, value);
  });
  const text = "Check why the sidebar renders on every keystroke";
  for (let n = 1; n <= text.length; n++) {
    if (n > 1) t.mock.timers.tick(32);
    state().setComposerInputFor(sid, text.slice(0, n));
  }
  t.mock.timers.tick(299);
  assert.equal(writes.length, 1);
  t.mock.timers.tick(1);
  assert.deepEqual(writes.map(value => JSON.parse(value).composerDrafts[sid]), [text.slice(0, 32), text]);
  for (const value of writes) {
    assert.deepEqual(JSON.parse(value).composerSettingsBySession[sid].resolved, web);
  }
  assert.deepEqual(state().composerSettingsBySession[sid].resolved, resolved);
  assert.deepEqual(snapshotSessionTransfer([sid]).composerSettingsBySession[sid].resolved, resolved);
});

test("offline reload restores all local settings and the search hint until the branch responds", async () => {
  const settings = {
    active_branch_id: "branch-a", thinking: "high", webSearch: false, fast: true,
    fastByModel: { "model-a": true }, permission_mode: "ask", effective_permission: "ask",
    permission_version: 9, branchSettingsPending: true, unattended: true, sandbox: true, draftTouched: ["webSearch"],
    agentInvocation: { agentId: "example" }, futureOption: { nested: "keep me" },
  };
  state().setComposerSettings({ ...settings, resolved }, sid);
  state().setComposerInputFor(sid, "still editing");
  window.dispatchEvent(new window.Event("pagehide"));
  const { useSessionStore: reloaded } = await import("../../../lib/session-store/index.ts?offline");
  const offline = reloaded.getState();
  assert.equal(offline.composerDrafts[sid], "still editing");
  const restored = offline.composerSettingsBySession[sid];
  assert.deepEqual(restored, { ...settings, resolved: web });
  assert.deepEqual(settingOrigin(restored.resolved, "web_search"), { follows: false, inherited: true });

  const loaded = { ...resolved, sources: { web_search: "agent" } };
  offline.setComposerSettings(branchSettingsPatch(restored, "branch-a", { resolved: loaded }), sid);
  const current = reloaded.getState().composerSettingsBySession[sid];
  assert.deepEqual(current.resolved, loaded);
  assert.deepEqual(settingOrigin(current.resolved, "web_search"), { follows: true, inherited: true });
  assert.equal(persisted().composerSettingsBySession[sid].resolved.sources.web_search, "agent");
  assert.equal(reloaded.getState().composerDrafts[sid], "still editing");
});

test("reading older snapshots and legacy settings preserves drafts without rewriting server details", () => {
  const settings = { thinking: "high", resolved };
  const old = { version: 1, composerDrafts: { [sid]: "legacy" }, composerSettingsBySession: { [sid]: settings } };
  for (const legacy of [false, true]) {
    localStorage.removeItem(key);
    if (legacy) {
      localStorage.setItem("composerSettings", JSON.stringify({ v: 1, map: old.composerSettingsBySession }));
      localStorage.setItem("composerDrafts", JSON.stringify({ v: 1, drafts: old.composerDrafts }));
    } else localStorage.setItem(key, JSON.stringify(old));
    assert.equal(drafts.readSessionDraftState().composerDrafts[sid], "legacy");
    if (!legacy) drafts.updateSessionDraftState(s => ({ ...s, pendingProjectsByChat: { [sid]: "project" } }));
    assert.deepEqual(persisted().composerSettingsBySession[sid], { ...settings, resolved: web });
    assert.deepEqual(persisted().composerDrafts, old.composerDrafts);
  }
});

test("a transfer saves only the committed draft and leaves the live branch snapshot intact", async (t) => {
  const { registerPendingTransfer, unregisterPendingTransfer } = await import(
    "../../../lib/tabs/transfer/pending-transfer-projection.ts"
  );
  const before = {
    version: 1, composerDrafts: { [sid]: "committed" },
    composerSettingsBySession: { [sid]: { webSearch: false, resolved } },
    pendingProjectsByChat: { [sid]: "previous" }, draftChannelChoices: {},
  };
  const after = {
    ...before, composerDrafts: { [sid]: "pending", other: "active draft" },
    composerSettingsBySession: { [sid]: { webSearch: true, futureOption: { resolved: "opaque" } } },
    pendingProjectsByChat: { [sid]: "new" },
  };
  registerPendingTransfer({ token: "transfer", payload: { chats: [{ chatKey: sid }] }, beforeSession: before });
  t.after(() => unregisterPendingTransfer("transfer"));
  assert.ok(drafts.replaceSessionDraftState(after));
  assert.deepEqual(persisted(), {
    ...before, composerDrafts: { [sid]: "committed", other: "active draft" },
    composerSettingsBySession: { [sid]: { webSearch: false, resolved: web } },
  });
  assert.equal(before.composerSettingsBySession[sid].resolved.values.model, "model-a");
  unregisterPendingTransfer("transfer");
  assert.ok(drafts.replaceSessionDraftState(after));
  assert.deepEqual(persisted(), after);
});
