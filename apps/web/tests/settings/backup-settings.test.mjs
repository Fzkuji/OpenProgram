// Settings > Backup: the backup being made and how the last one ended, waiting
// for a restore over the restart, and what a failed one says.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  stubs: { "@/lib/i18n": STUBS.i18n },
  replace: {
    "/lib/settings/settings-urls.ts": 'export const BACKUPS_URL = "/api/backups";',
    "/lib/chat/run/local-running.ts": "export const useHasLocalOpenProgramWork = () => false;",
    "/settings/sections/general-section.tsx": "export const SettingsDropdown = () => null;",
    "/settings/sections/project-snapshots-section.tsx": "export const ProjectSnapshotsSection = () => null;",
    "/components/ui/switch.tsx": "export const Switch = () => null;",
    "/components/ui/confirm-dialog.tsx": "import { createElement as h } from 'react'; export const ConfirmDialog = ({ onConfirm }) => h('button', { onClick: onConfirm }, 'confirm');",
  },
});
installDom();
// The sign-in module binds it when it is loaded.
window.fetch = (...args) => globalThis.fetch(...args);
const { act, createElement: h } = await import("react");
const { backupDownloadUrl, backupFailureText, backupPercent, isBackupProblem, restoreOutcome, runningBackupText, waitForRestore } =
  await import("../../lib/settings/backups.ts");
const { BackupSettings } = await import("../../components/settings/sections/backup-settings.tsx");
const { invalidateAllSettings, refreshSettings } = await import("../../lib/prefs/settings-cache.ts");
const en = (english) => english;
const zh = (_english, chinese) => chinese;

const settle = () => act(() => new Promise((resolve) => setTimeout(resolve, 20)));
const reply = (over = {}) => ({
  backups: [{ name: "a.tar.gz", size: 2048, created_at: 1_700_000_000, kind: "auto" }], directory: "/state/backups", folder_error: null,
  automatic: "daily", automatic_kept: 5, pending_restore: null, last_restore: null, running: null, last_backup: null, ...over,
});

test("what is said of a backup being made", () => {
  assert.equal(runningBackupText({ kind: "manual", started_at: 1 }, en), "reading what there is…");
  const writing = { kind: "auto", started_at: 1, phase: "writing", done: 421, total: 1000 };
  assert.equal(backupPercent(writing), 42);
  assert.equal(runningBackupText(writing, en), "Automatic backup: writing, 42%");
  assert.equal(runningBackupText({ ...writing, phase: "checking" }, zh), "自动备份：正在检查文件，42%");
});

test("every reason of the Worker has a sentence in both languages", () => {
  for (const code of ["disk_full", "folder_missing", "not_writable", "source", "busy", "cancelled", "interrupted", "crashed"]) {
    const [english, chinese] = [en, zh].map((text) => backupFailureText(code, "A file could not be read: /x", "/state/backups", text));
    assert.ok(english && /[\u4e00-\u9fff]/.test(chinese), code);
  }
  assert.match(backupFailureText("disk_full", "", "/state/backups", en), /disk .* is full \(\/state\/backups\)/);
  assert.equal(backupFailureText("failed", "ValueError: odd", "/b", en), "ValueError: odd");
  assert.equal(isBackupProblem({ ok: false, code: "disk_full" }), true);
  assert.equal(isBackupProblem({ ok: false, code: "cancelled" }), false);
});

test("the page follows a backup it did not start, cancels it, and says why the last one failed", async () => {
  let page = reply({ running: { kind: "auto", started_at: 1, phase: "writing", done: 1, total: 4 } });
  const sent = [];
  globalThis.fetch = async (url, init) => {
    if (init?.method === "POST") {
      sent.push(url);
      page = reply({ last_backup: { kind: "auto", started_at: 1, finished_at: 2, ok: false, code: "cancelled", error: "The backup was cancelled." } });
      return new Response('{"cancelled": true}');
    }
    return new Response(JSON.stringify(page));
  };
  invalidateAllSettings();
  const view = await render(h(BackupSettings));
  await settle();
  assert.match(document.body.textContent, /Automatic backup: writing, 25%/);
  assert.equal(document.querySelector('[role="progressbar"]').getAttribute("aria-valuenow"), "25");
  const button = (label) => [...document.querySelectorAll("button")].find((one) => one.textContent === label);
  assert.equal(button("Create backup"), undefined);
  assert.ok(button("Restore").disabled, "a restore would end the backup");
  await act(async () => button("Cancel").click());
  await settle();
  assert.deepEqual(sent, ["/api/backups/cancel"]);
  assert.match(document.body.textContent, /The last backup was not made.*It was cancelled\./);
  assert.equal(document.querySelector('[role="alert"]'), null);
  assert.ok(button("Create backup"));
  // A long path breaks anywhere, so it does not run under the button beside it.
  assert.equal([...document.querySelectorAll("span")].find((one) => one.textContent === "/state/backups").className, "[overflow-wrap:anywhere]");

  page = reply({ last_backup: { kind: "auto", started_at: 1, finished_at: 2, ok: false, code: "disk_full", error: "full" } });
  await act(() => refreshSettings("/api/backups"));
  await settle();
  assert.match(document.querySelector('[role="alert"]').textContent, /Free some space/);
  page = reply({ backups: [], folder_error: "The backups folder cannot be reached: /state/backups",
    last_backup: { kind: "auto", started_at: 1, finished_at: 2, ok: true, name: "a.tar.gz", size: 2048 } });
  await act(() => refreshSettings("/api/backups"));
  await settle();
  assert.match(document.querySelector('[role="alert"]').textContent, /cannot be reached/);
  assert.match(document.body.textContent, /Last backup.*2 KB/);
  await view.unmount();
});

test("the wait goes on while the Worker is away, until this restore's outcome", async () => {
  const answers = [
    () => { throw new Error("connection refused"); },
    () => ({ ok: false, status: 503 }),
    () => ({ ok: true, json: async () => ({ last_restore: { id: "old", ok: true } }) }),
    () => ({ ok: true, json: async () => ({ last_restore: { id: "mine", ok: true } }) }),
  ];
  globalThis.fetch = async () => answers.shift()();
  assert.deepEqual(await waitForRestore("mine", { lookMs: 1 }), { id: "mine", ok: true });
  assert.equal(answers.length, 0);
  globalThis.fetch = async () => ({ ok: false });
  assert.equal(await waitForRestore("mine", { lookMs: 1, waitMs: 5 }), null);
});

test("a browser the restarted Worker refuses learns that the restore ended, and the App renews its sign-in", async () => {
  let asked = 0;
  globalThis.fetch = async () => { asked += 1; return new Response("{}", { status: 401 }); };
  assert.equal(await waitForRestore("mine", { lookMs: 1 }), "signed-out");
  assert.equal(asked, 1);

  let page = reply();
  globalThis.fetch = async (url, init) => (page === null ? new Response("{}", { status: 401 })
    : init?.method === "POST" ? (page = null, new Response('{"id": "mine"}')) : new Response(JSON.stringify(page)));
  invalidateAllSettings();
  const view = await render(h(BackupSettings));
  await settle();
  const button = (label) => [...document.querySelectorAll("button")].find((one) => one.textContent === label);
  await act(async () => button("Restore").click());
  await act(async () => button("confirm").click());
  await act(() => new Promise((resolve) => setTimeout(resolve, 1700)));
  assert.match(document.querySelector('[role="alert"]').textContent, /has ended.*openprogram web/);
  assert.doesNotMatch(document.body.textContent, /Restoring\./);
  await view.unmount();

  // The App fetches the new token and goes on asking.
  let refreshed = 0;
  window.openprogramDesktop = { refreshOwnerAuth: async () => { refreshed += 1; return "t".repeat(43); } };
  const answers = [{ ok: false, status: 401 }, { ok: true, json: async () => ({ last_restore: { id: "mine", ok: true } }) }];
  globalThis.fetch = async (url) => (url === "/api/auth/bootstrap" ? { status: 204 } : answers.shift());
  assert.deepEqual(await waitForRestore("mine", { lookMs: 1 }), { id: "mine", ok: true });
  assert.equal(refreshed, 1);
  delete window.openprogramDesktop;
});

test("a list that cannot be read says why, and Try again brings it", async () => {
  const warn = console.warn;
  console.warn = () => {};
  let answer = () => new Response(JSON.stringify({ error: "PermissionError: backups" }), { status: 500 });
  globalThis.fetch = async () => answer();
  invalidateAllSettings();
  const view = await render(h(BackupSettings));
  await settle();
  assert.match(document.querySelector('[role="alert"]').textContent, /Couldn't read the backups.*PermissionError: backups/);
  answer = () => new Response(JSON.stringify(reply()));
  await act(async () => [...document.querySelectorAll("button")].find((one) => one.textContent === "Try again").click());
  await settle();
  assert.equal(document.querySelector('[role="alert"]'), null);
  assert.match(document.body.textContent, /Automatic.*2 KB/);
  await view.unmount();
  console.warn = warn;
});

test("the page keeps saying how the last restore ended", async () => {
  let page = reply({ last_restore: { id: "a", ok: true, archive: "a.tar.gz", finished_at: 1_700_000_000 } });
  globalThis.fetch = async () => new Response(JSON.stringify(page));
  invalidateAllSettings();
  const view = await render(h(BackupSettings));
  await settle();
  assert.match(document.body.textContent, /Last restore.*2023.*a\.tar\.gz/);
  page = reply({ last_restore: { id: "a", ok: false, archive: "a.tar.gz", error: "bad file", previous_state: true } });
  await act(() => refreshSettings("/api/backups"));
  await settle();
  assert.match(document.body.textContent, /The last restore failed.*Nothing was changed\. bad file/);
  await view.unmount();
});

test("a failure says whether the earlier state is back", () => {
  assert.match(restoreOutcome({ id: "a", ok: false, error: "bad file", previous_state: true }, en), /Nothing was changed\. bad file/);
  assert.match(restoreOutcome({ id: "a", ok: false, safety: "s.tar.gz", previous_state: false }, en), /in the backup s\.tar\.gz/);
  const interrupted = { id: "a", ok: false, code: "interrupted", error: "OpenProgram stopped", previous_state: true };
  assert.match(restoreOutcome(interrupted, zh), /内容没有改变。恢复完成之前 OpenProgram 停止了/);
  assert.match(restoreOutcome(null, en), /no result in time/);
  assert.equal(backupDownloadUrl("a b.tar.gz"), "/api/backups/a%20b.tar.gz/download");
});

test("the page is in the Settings navigation", () => {
  const read = (path) => readFileSync(new URL(`../../${path}`, import.meta.url), "utf8");
  assert.match(read("components/settings/settings-tabs-layout.tsx"), /href: "\/settings\/backup"/);
  assert.match(read("app/(shell)/settings/backup/page.tsx"), /BackupSettings/);
});
