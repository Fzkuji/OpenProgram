// Settings > Backup > Project snapshots: the space of each project, why one has
// none, deleting after a question, and the reasons in both languages.
import assert from "node:assert/strict";
import test from "node:test";

import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/lib/format-utils/toast": "export const showToast = (message) => { (globalThis.__toasts ??= []).push(message); };",
  },
  replace: {
    "/lib/settings/settings-urls.ts": 'export const PROJECT_SNAPSHOTS_URL = "/api/project-snapshots"; export const SETTINGS_URL = "/api/settings";',
    "/settings/sections/general-section.tsx": [
      "import { createElement } from 'react';",
      "export const SettingsDropdown = ({ value, options, onChange }) => createElement('select',",
      "  { value, onChange: () => {}, 'data-choose': '' }, options.map((one) => createElement('option', { key: one.value, value: one.value, onClick: () => onChange(one.value) }, one.label)));",
    ].join("\n"),
    "/components/ui/confirm-dialog.tsx": [
      "import { createElement } from 'react';",
      "export const ConfirmDialog = ({ title, description, onConfirm, onCancel }) => createElement('div', { role: 'alertdialog' }, title, description,",
      "  createElement('button', { onClick: onCancel }, 'No'), createElement('button', { onClick: onConfirm }, 'Yes'));",
    ].join("\n"),
  },
});
installDom();
const { act, createElement: h } = await import("react");
const { noSnapshotReason } = await import("../../lib/files/project-snapshots.ts");
const { ProjectSnapshotsSection } = await import("../../components/settings/sections/project-snapshots-section.tsx");
const { getQueryClient } = await import("../../lib/query-client.ts");
const { invalidateAllSettings } = await import("../../lib/prefs/settings-cache.ts");

const settle = () => act(() => new Promise((resolve) => setTimeout(resolve, 20)));
const limits = { files: 50_000, bytes: 2 * 2 ** 30, total_bytes: 5 * 2 ** 30, days: 30 };
const small = { id: "a1", folder: "/work/small", bytes: 3 * 2 ** 20, turns: 1, last: 1_700_000_000, refused: null, left_out: ["references"] };
const large = { id: "b2", folder: "/work/large", bytes: 0, turns: 0, last: null, refused: "too_large" };

test("every reason of the Worker has a sentence in both languages", () => {
  const seen = new Set();
  for (const reason of ["too_large", "no_git", "disk_full", "no_folder", "off", "home", "first_copy", "failed"]) {
    const english = noSnapshotReason(reason, limits, (en) => en);
    assert.match(noSnapshotReason(reason, limits, (_en, zh) => zh), /[\u4e00-\u9fff]/, reason);
    seen.add(english);
  }
  assert.equal(seen.size, 8);
  assert.match(noSnapshotReason("off", limits, (en) => en), /^Small files are scanned instead of taking snapshots/);
});

test("the section shows the space and the reasons, and deletes only after a yes", async () => {
  let projects = [small, large];
  const sent = [];
  globalThis.fetch = async (url, init) => {
    if (init?.method && init.method !== "GET") {
      sent.push([init.method, url, init.body]);
      if (init.method === "DELETE") projects = [large];
      return new Response('{"ok": true}', { headers: { "content-type": "application/json" } });
    }
    return new Response(JSON.stringify({ projects, bytes: projects.reduce((sum, one) => sum + one.bytes, 0), mode: "snapshots", limits }));
  };
  invalidateAllSettings();
  const view = await render(h(ProjectSnapshotsSection));
  await settle();
  const shown = () => document.body.textContent;
  assert.match(shown(), /Space used.*3(\.0)? MB/);
  assert.match(shown(), /\/work\/small3(\.0)? MB · changes of 1 turn · last snapshot .*2023.* · left out, large and ignored by Git: references/);
  assert.match(shown(), /\/work\/large.*more than 50,000 files or 2 GB/);
  const deletes = [...document.querySelectorAll("button[aria-label]")];
  assert.deepEqual(deletes.map((one) => one.getAttribute("aria-label")), ["Delete the snapshots of /work/small"]);
  const button = (label) => [...document.querySelectorAll("button")].find((one) => one.textContent === label);

  await act(async () => deletes[0].click());
  assert.match(document.querySelector('[role="alertdialog"]').textContent, /files of the project stay.*can no longer restore/);
  await act(async () => button("No").click());
  assert.deepEqual(sent, []);
  await act(async () => deletes[0].click());
  await act(async () => button("Yes").click());
  await settle();
  assert.deepEqual(sent.map(([method, url]) => [method, url]), [["DELETE", "/api/project-snapshots/a1"]]);
  assert.doesNotMatch(shown(), /\/work\/small/);

  await act(async () => document.querySelector('option[value="scan"]').click());
  await settle();
  assert.deepEqual(JSON.parse(sent[1][2]), { key: "execution.file_snapshots", value: "scan" });
  await view.unmount();
});

test("a list that could not be read says so and can be asked for again", async () => {
  globalThis.fetch = async () => new Response('{"error": "boom"}', { status: 500 });
  getQueryClient().clear();
  const view = await render(h(ProjectSnapshotsSection));
  try {
    await settle();
    assert.match(document.querySelector('[role="alert"]').textContent, /could not be read\.boom/);
    assert.match(document.body.textContent, /Try again/);
  } finally {
    await view.unmount();  // The read is repeated as long as the section is shown.
  }
});
