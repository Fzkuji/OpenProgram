// Settings > Storage: sizes by kind, measuring, clearing after a question, conversations
// by size, and the notice about a disk that is almost full.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "next/link": "import { createElement as h } from 'react'; export default (props) => h('a', props);",
    "next/navigation": "export const usePathname = () => '/settings/storage';",
    "../../chat/recording/saved-recordings": "export const SavedRecordingsSection = () => null;",
  },
  replace: {
    "/lib/settings/settings-urls.ts": 'export const STORAGE_URL = "/api/storage"; export const SETTINGS_URL = "/api/settings";',
    "/settings/sections/schema-settings.tsx": "export const SchemaSettings = () => null;",
    "/components/ui/confirm-dialog.tsx": "import { createElement as h } from 'react'; export const ConfirmDialog = ({ title, description, onConfirm }) => h('div', { role: 'alertdialog' }, title, description, h('button', { onClick: onConfirm }, 'confirm'));",
    "/lib/session-store/index.ts": "const listeners = new Set(); let state = { runningTasks: {} }; export const useSessionStore = Object.assign((pick) => pick(state), { getState: () => state, setState: (next) => { state = { ...state, ...next }; for (const one of listeners) one(state); }, subscribe: (one) => { listeners.add(one); return () => listeners.delete(one); } });",
  },
});
installDom();
// The sign-in module binds it when it is loaded.
window.fetch = (...args) => globalThis.fetch(...args);
const { act, createElement: h } = await import("react");
const { QueryClientProvider } = await import("@tanstack/react-query");
const { getQueryClient } = await import("../../lib/query-client.ts");
const { clearedText, diskWarning, measureFailureText, measuringText, sizeText, storageFailureText } = await import("../../lib/settings/storage.ts");
const { StorageSettings } = await import("../../components/settings/sections/storage-settings.tsx");
const { DiskNotices } = await import("../../components/settings/disk-notices.tsx");
const { invalidateAllSettings } = await import("../../lib/prefs/settings-cache.ts");
const { useSessionStore } = await import("@/lib/session-store");
const en = (english) => english;
const zh = (_english, chinese) => chinese;
const GB = 1024 ** 3;

const settle = () => act(() => new Promise((resolve) => setTimeout(resolve, 30)));
const button = (name) => [...document.querySelectorAll("button")].find((one) => (one.getAttribute("aria-label") ?? one.textContent) === name);
const kind = (id, label, bytes, clearable = 0, page = "") => ({
  id, label, label_zh: label, about: `About ${label}.`, about_zh: "", loses: clearable ? `What ${label} loses.` : "", loses_zh: "", lossless: false, page, bytes, clearable,
});
const reply = (over = {}) => ({
  directory: "/state", disk: { free: 40 * GB, total: 100 * GB, level: "ok" }, measured_at: Date.now() / 1000, old: false, total: 3 * GB, unreadable: 0,
  categories: [kind("caches", "Caches", GB, GB), kind("versions", "Versions", GB, 0, "/settings/versions"), kind("logs", "Logs", 0)],
  conversations: 1, running: null, failed: null, clearing: null, ...over,
});

/** The Worker: `routes` by `METHOD /path` without the query; `sent` holds what changed something. */
function worker(routes) {
  const sent = [];
  globalThis.fetch = async (address, init = {}) => {
    const route = `${init.method ?? "GET"} ${String(address).split("?")[0]}`;
    if (init.method === "POST") sent.push([route, JSON.parse(init.body ?? "{}")]);
    const answer = routes[route];
    if (!answer) return new Response("{}", { status: 404 });
    const said = typeof answer === "function" ? answer() : answer;
    return new Response(JSON.stringify(said), { status: said.error ? 409 : 200 });
  };
  return sent;
}
async function open() {
  invalidateAllSettings();
  const client = getQueryClient();
  client.clear();
  const view = await render(h(QueryClientProvider, { client }, h(StorageSettings)));
  await settle();
  return view;
}

test("sizes and sentences in both languages", () => {
  assert.deepEqual([100, 2048, 5 * 1024 ** 2, 1.25 * GB].map(sizeText), ["100 B", "2 KB", "5 MB", "1.3 GB"]);
  assert.equal(measuringText({ started_at: 1, files: 1200, bytes: GB }, en), "Measuring: 1,200 files, 1 GB");
  assert.match(diskWarning({ free: 1, level: "full" }, en), /No message is sent/);
  assert.match(diskWarning({ free: GB, level: "low" }, zh), /磁盘空间即将用完/);
  assert.equal(diskWarning({ free: GB, level: "ok" }, en) + diskWarning({}, en), "");
  assert.equal(clearedText({ freed: 2048, left: 1 }, en), "Freed 2 KB. 1 part is in use and stayed.");
  assert.equal(measureFailureText({ code: "failed", message: "OSError: gone" }, zh), "未能统计大小：OSError: gone");
  assert.match(measureFailureText({ code: "crashed", message: "said" }, zh), /统计进程提前结束/);
  for (const code of ["busy", "in_use", "interrupted", "crashed"]) assert.match(storageFailureText(code, "said", zh), /[\u4e00-\u9fff]/);
});

test("a kind is cleared after a question that names what is lost", async () => {
  const sent = worker({
    "GET /api/storage": () => reply(),
    "GET /api/storage/conversations": { rows: [], next: null, total: 0 },
    "POST /api/storage/caches/clear": { category: "caches", freed: GB, left: 0 },
  });
  const view = await open();
  const shown = document.body.textContent;
  assert.match(shown, /40 GB free of 100 GB/);
  assert.match(shown, /OpenProgram uses 3 GB/);
  assert.ok(shown.includes("About Caches.") && !shown.includes("About Logs."), "a kind that takes nothing is left out");
  assert.equal([...document.querySelectorAll("a")].find((one) => one.textContent === "Manage").getAttribute("href"), "/settings/versions");
  await act(async () => button("Clear 1 GB").click());
  assert.match(document.querySelector("[role=alertdialog]").textContent, /This frees 1 GB\. What Caches loses\./);
  assert.deepEqual(sent, []);
  await act(async () => button("confirm").click());
  await settle();
  assert.deepEqual(sent.map(([route]) => route), ["POST /api/storage/caches/clear"]);
  await view.unmount();
});

test("the first visit measures by itself, shows how far it is and can be ended", async () => {
  let page = reply({ measured_at: null, old: true, categories: [], total: 0 });
  const sent = worker({
    "GET /api/storage": () => page,
    "POST /api/storage/measure": () => { page = { ...page, running: { started_at: 1, files: 5, bytes: 2048 } }; return { started: true }; },
    "POST /api/storage/measure/cancel": () => { page = { ...page, running: null }; return { cancelled: true }; },
  });
  const view = await open();
  await settle();
  assert.match(document.body.textContent, /Measuring: 5 files, 2 KB/);
  await act(async () => button("Cancel").click());
  await settle();
  assert.match(document.body.textContent, /Not measured yet\./);
  assert.deepEqual(sent.map(([route]) => route), ["POST /api/storage/measure", "POST /api/storage/measure/cancel"], "it does not begin again by itself");
  await view.unmount();
});

test("a copy made before an update is listed and deleted after a question", async () => {
  const copies = [{ name: "pre-switch-su_2", kind: "update", created_at: 1_700_000_000, bytes: GB }];
  const sent = worker({
    "GET /api/storage": () => reply({ update_copies: [...copies] }),
    "GET /api/storage/conversations": { rows: [], next: null, total: 0 },
    "POST /api/storage/update-copies/pre-switch-su_2/delete": () => { copies.length = 0; return { freed: GB, left: 0 }; },
  });
  const view = await open();
  assert.match(document.body.textContent, /1 GB · pre-switch-su_2/);
  const remove = [...document.querySelectorAll("button")].find((one) => one.getAttribute("aria-label")?.startsWith("Delete the copy of"));
  await act(async () => remove.click());
  assert.deepEqual(sent, []);
  await act(async () => button("confirm").click());
  await settle();
  assert.deepEqual(sent.map(([route]) => route), ["POST /api/storage/update-copies/pre-switch-su_2/delete"]);
  assert.doesNotMatch(document.body.textContent, /pre-switch-su_2/);
  await view.unmount();
});

test("a conversation is archived, and deleted after a question", async () => {
  const rows = [{ id: "s1", title: "Large", bytes: GB, attachments: 2048, updated_at: 1_700_000_000, archived: false }];
  const sent = worker({
    "GET /api/storage": () => reply(),
    "GET /api/storage/conversations": () => ({ rows, next: null, total: rows.length }),
    "POST /api/sessions/archive": () => { rows[0] = { ...rows[0], archived: true }; return { ok: true }; },
    "POST /api/sessions/delete": () => { rows.length = 0; return { deleted: true }; },
  });
  const view = await open();
  await settle();
  assert.match(document.body.textContent, /Large1 GB · 2 KB in files/);
  await act(async () => button("Archive").click());
  await settle();
  assert.ok(button("Unarchive"));
  await act(async () => button("Delete Large").click());
  assert.match(document.querySelector("[role=alertdialog]").textContent, /with its messages and files, 1 GB/);
  await act(async () => button("confirm").click());
  await settle();
  assert.deepEqual(sent, [["POST /api/sessions/archive", { session_id: "s1" }], ["POST /api/sessions/delete", { session_id: "s1" }]]);
  assert.match(document.body.textContent, /No conversations yet\./);
  await view.unmount();
});

test("every conversation can be listed, also past the first hundred", async () => {
  const all = Array.from({ length: 130 }, (_, at) => ({ id: `s${at}`, title: `Talk ${at}`, bytes: GB - at, attachments: 0, updated_at: 1, archived: false }));
  worker({ "GET /api/storage": () => reply() });
  const rest = globalThis.fetch;
  globalThis.fetch = async (address, init) => {
    const url = new URL(String(address), "http://localhost");
    if (url.pathname !== "/api/storage/conversations") return rest(address, init);
    const offset = Number(url.searchParams.get("offset")), end = offset + Number(url.searchParams.get("limit"));
    return new Response(JSON.stringify({ rows: all.slice(offset, end), next: end < all.length ? end : null, total: all.length }));
  };
  const view = await open();
  await settle();
  for (let shown = 20; shown < 130; shown += 20) {
    await act(async () => button(`Show more (${shown} of 130)`).click());
    await settle();
  }
  assert.ok(document.body.textContent.includes("Talk 129") && !document.body.textContent.includes("Show more"));
  await view.unmount();
});

test("a kind with a page of its own can be cleared and managed", async () => {
  worker({
    "GET /api/storage": () => reply({ categories: [kind("backups", "Backups", GB, GB, "/settings/backup")], failed: { code: "timeout", message: "too long" } }),
    "GET /api/storage/conversations": { rows: [], next: null, total: 0 },
  });
  const view = await open();
  assert.ok(button("Clear 1 GB") && [...document.querySelectorAll("a")].some((one) => one.getAttribute("href") === "/settings/backup"));
  assert.match(document.querySelector("[role=alert]").textContent, /The sizes were not measured: too long/);
  await view.unmount();
});

test("a low disk is said once, and at once after a message was refused", async () => {
  let disk = { free: GB, total: 100 * GB, level: "low" };
  let reads = 0;
  worker({ "GET /api/storage/disk": () => { reads += 1; return disk; } });
  const said = [];
  const onToast = (event) => said.push(event.detail);
  window.addEventListener("op:toast", onToast);
  const view = await render(h(DiskNotices));
  await settle();
  assert.equal(reads, 0, "a start asks nothing");
  const reply = () => act(async () => { useSessionStore.setState({ runningTasks: { a: {} } }); useSessionStore.setState({ runningTasks: {} }); });
  await reply();
  await settle();
  assert.equal(said.length, 1);
  assert.match(said[0].message, /almost full \(1 GB free\)/);
  assert.equal(said[0].link.href, "/settings/storage");
  await reply();
  await settle();
  assert.equal(reads, 1, "not again within five minutes");
  disk = { free: 5, total: 100 * GB, level: "full" };
  await act(async () => window.dispatchEvent(new CustomEvent("op:disk-full")));
  await settle();
  assert.equal(said.length, 2);
  assert.equal(said[1].tone, "error");
  window.removeEventListener("op:toast", onToast);
  await view.unmount();
});

test("the page is reached from Settings, the command palette and the settings search", () => {
  const read = (path) => readFileSync(new URL(`../../${path}`, import.meta.url), "utf8");
  assert.match(read("components/settings/settings-tabs.ts"), /id: "storage"/);
  assert.match(read("app/(shell)/settings/storage/page.tsx"), /StorageSettings/);
  assert.match(read("components/app-core.tsx"), /<DiskNotices \/>/);
});

// An answer kept for a page that is gone holds a timer, and with it this process.
test.after(() => getQueryClient().clear());
