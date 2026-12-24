// Settings > Versions: the sentences it shows, and how notices come up one at a time.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  stubs: { "@/lib/i18n": STUBS.i18n },
  replace: {
    "/lib/tabs/navigation/open-session.ts": "export const openSession = (id) => { globalThis.__opened = id; };",
    "/lib/format-utils/toast.ts": "export const showToast = (message) => { globalThis.__toasts.push(message); };",
  },
});
const window = installDom();
globalThis.HTMLFormElement = window.HTMLFormElement;
globalThis.__toasts = [];

const { createElement: h } = await import("react");
const { QueryClient, QueryClientProvider } = await import("@tanstack/react-query");
const { VersionsSettings } = await import("../../components/settings/sections/versions-settings.tsx");
const {
  createNoticeRunner, listedVersions, noticeToast, savedEditsTitle, versionName,
} = await import("../../lib/settings/versions.ts");

const en = (english) => english;

const page = (overrides = {}) => ({
  managed: true,
  current: { id: "b", number: 14, since: 1794100000, on_probation: false, returned_from: null },
  fallback: { id: "a", number: 13 },
  versions: [],
  unapplied: [],
  ...overrides,
});

test("a version reads as its release name", () => {
  assert.equal(versionName({ number: 3, name: "1.6.0.001" }, en), "1.6.0.001");
  assert.equal(versionName({ number: 3 }, en), "Version 3");
  assert.equal(versionName(null, en), "This version");
});

test("local versions are listed only when asked, and the one in use always", () => {
  const versions = [
    { id: "c", name: "1.6.0.002", local: true, current: true },
    { id: "b", name: "1.6.0.001", local: true, current: false },
    { id: "a", name: "1.6.0", local: false, current: false },
  ];
  assert.deepEqual(listedVersions(versions, false).map((v) => v.name), ["1.6.0.002", "1.6.0"]);
  assert.deepEqual(listedVersions(versions, true).map((v) => v.name), ["1.6.0.002", "1.6.0.001", "1.6.0"]);
});

test("saved edits count their files", () => {
  assert.equal(savedEditsTitle({ stamp: "s", files: 1, found_at: null }, en), "1 file");
  assert.match(savedEditsTitle({ stamp: "s", files: 3, found_at: 1794100000 }, en), /^3 files, found /);
});

test("the two notices read as drawn and link where the answer is", () => {
  const returned = noticeToast({ id: "r", kind: "returned", at: 1, number: 15, session_id: "s 1" }, en);
  assert.equal(returned.message, "Version 15 didn't work, so OpenProgram went back to the last good version.");
  assert.deepEqual(returned.link, { label: "See why", href: "/s/s%201" });
  assert.equal(noticeToast({ id: "r", kind: "returned", at: 1 }, en).link.href, "/settings/versions");
  const edits = noticeToast({ id: "e", kind: "direct_edits", at: 1, files: 3 }, en);
  assert.equal(edits.message, "Your direct edits to 3 files are saved, but not in use.");
  assert.deepEqual(edits.link, { label: "Open Versions", href: "/settings/versions" });
});

test("notices come up one at a time, and each only once", async () => {
  const log = [];
  let release = () => {};
  const poll = createNoticeRunner({
    fetchNotices: async () => [{ id: "one" }, { id: "two" }],
    acknowledge: async (ids) => { log.push(["ack", ...ids]); },
    show: (notice) => log.push(["show", notice.id]),
    wait: () => new Promise((resolve) => { release = resolve; }),
  });
  const running = poll();
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.deepEqual(log, [["show", "one"], ["ack", "one"]]);
  release();
  await new Promise((resolve) => setTimeout(resolve, 0));
  release();
  await running;
  await poll();
  assert.deepEqual(log, [["show", "one"], ["ack", "one"], ["show", "two"], ["ack", "two"]]);
});

test("a failed read shows nothing and does not stop the next one", async () => {
  const shown = [];
  let fail = true;
  const poll = createNoticeRunner({
    fetchNotices: async () => { if (fail) throw new Error("restarting"); return [{ id: "one" }]; },
    acknowledge: async () => {},
    show: (notice) => shown.push(notice.id),
    wait: async () => {},
  });
  await poll();
  fail = false;
  await poll();
  assert.deepEqual(shown, ["one"]);
});

const settle = () => new Promise((resolve) => setTimeout(resolve, 0));

async function mount(overview) {
  const posts = [];
  globalThis.fetch = async (url, init) => {
    if (init?.method === "POST") {
      posts.push([url, JSON.parse(init.body)]);
      return { ok: true, status: 200, text: async () => JSON.stringify({ session_id: "versions_1" }) };
    }
    return { ok: true, status: 200, text: async () => JSON.stringify(overview) };
  };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
  const view = await render(h(QueryClientProvider, { client }, h(VersionsSettings)));
  await view.act(settle);
  await view.act(settle);
  return { view, posts };
}

function button(view, row, label) {
  const field = [...view.container.querySelectorAll("[data-slot=version-row]")].find((el) => el.textContent.includes(row));
  return [...(field?.querySelectorAll("button") ?? [])].find((el) => el.textContent === label);
}

const keptPage = page({
  versions: [
    { id: "c", number: 15, name: "1.6.1", local: false, summary: "", built_at: 1794200000, commit: "e", current: true, can_undo_change: false },
    { id: "b", number: 14, name: "1.6.0.001", local: true, summary: "Added a summary", built_at: 1794100000, commit: "c", current: false, can_undo_change: true },
    { id: "a", number: 13, name: "1.6.0", local: false, summary: "", built_at: 1794000000, commit: "d", current: false, can_undo_change: false },
  ],
  unapplied: [{ stamp: "s1", files: 3, found_at: 1794100000 }],
});

test("the page lists releases, with local versions behind a switch", async () => {
  const { view } = await mount(keptPage);
  const body = view.container.textContent;
  for (const heading of ["Versions on this computer", "Show local versions", "In use", "Edits saved but not in use"]) {
    assert.ok(body.includes(heading), heading);
  }
  assert.equal(body.includes("1.6.0.001"), false, "a local version is hidden by default");
  assert.equal(button(view, "1.6.1", "Switch to this version"), undefined, "the version in use has no switch");
  assert.ok(button(view, "1.6.0", "Switch to this version"));
  await view.act(async () => { view.container.querySelector("[role=switch]").click(); await settle(); });
  assert.ok(view.container.textContent.includes("1.6.0.001"));
  assert.ok(view.container.textContent.includes("Local"));
  await view.unmount?.();
});

test("Go back asks the server and opens the conversation without a dialog", async () => {
  globalThis.__opened = null;
  const { view, posts } = await mount(keptPage);
  await view.act(async () => { button(view, "1.6.0", "Switch to this version").click(); await settle(); await settle(); });
  assert.deepEqual(posts, [["/api/versions/undo", { version: "a", how: "go_back" }]]);
  assert.equal(globalThis.__opened, "versions_1");
  await view.unmount?.();
});

test("an install without versions says so", async () => {
  const { view } = await mount({ managed: false, versions: [], unapplied: [] });
  try {
    assert.ok(view.container.textContent.includes("This copy doesn't keep versions"));
    const buttons = [...view.container.querySelectorAll("button")];
    const nonCopyButtons = buttons.filter((b) => !/Copy/i.test(b.getAttribute("aria-label") ?? ""));
    assert.deepEqual(nonCopyButtons.map((b) => b.textContent), ["Report…"], "only a problem report, no version action");
    assert.equal(buttons.length, 3, "CLI upgrade commands have copy buttons");
  } finally {
    await view.unmount?.();
  }
});

test("both notices are the warning toast at one width, and only those are", () => {
  const source = (path) => readFileSync(new URL(`../../${path}`, import.meta.url), "utf8");
  const notices = source("components/settings/version-notices.tsx");
  assert.match(notices, /tone: "warn"/);
  assert.match(notices, /uniformWidth: true/);
  assert.match(source("components/ui/toast-host.tsx"), /it\.uniformWidth \? " w-\[520px\]/);
});

test("the notices are read as the page opens and again only after the connection dropped", async () => {
  const { VersionNotices } = await import("../../components/settings/version-notices.tsx");
  let reads = 0;
  const previous = globalThis.fetch;
  globalThis.fetch = async (url) => {
    if (String(url).includes("/api/versions/notices")) reads += 1;
    return new Response(JSON.stringify({ notices: [] }), { headers: { "content-type": "application/json" } });
  };
  const connection = (connected) =>
    window.dispatchEvent(new window.CustomEvent("op:browser-connection", { detail: { connected } }));
  const view = await render(h(VersionNotices));
  try {
    await view.act(async () => { await settle(); await settle(); });
    assert.equal(reads, 1);
    // The page connects a moment after it opened: nothing new to read.
    await view.act(async () => { connection(true); await settle(); await settle(); });
    assert.equal(reads, 1);
    // A restart is where a notice comes from: the next connection reads.
    await view.act(async () => { connection(false); connection(true); await settle(); await settle(); });
    assert.equal(reads, 2);
  } finally {
    globalThis.fetch = previous;
    await view.unmount?.();
  }
});
