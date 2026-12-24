// The recordings on the disk: listed on the Routines tab and in Settings,
// Storage, put into a new chat, and deleted after a question.
import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";
import { installLoader, STUBS } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

const seen = { drafts: [], toasts: [], confirms: [], agreed: true, barOpen: true };
globalThis.__saved = seen;
installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "next/link": "import { createElement as h } from 'react'; export default (props) => h('a', props);",
    "@/lib/desktop/bridge/bridge-api": "export const desktopBridge = () => ({ recording: { barOpen: async () => globalThis.__saved.barOpen } });",
    "@/lib/tabs/navigation/open-session": "export const openNewChat = (options) => { globalThis.__saved.drafts.push(options); return 'draft-1'; };",
    "@/lib/format-utils/toast": "export const showToast = (message, options) => globalThis.__saved.toasts.push([message, options?.tone]);",
  },
  replace: {
    "/components/ui/confirm-dialog.tsx": "export const confirmAction = async (asked) => { globalThis.__saved.confirms.push(asked); return globalThis.__saved.agreed; };",
    "/lib/settings/settings-urls.ts": 'export const STORAGE_URL = "/api/storage";',
  },
});
installDom();
window.fetch = (...args) => globalThis.fetch(...args);

const { createElement: h } = await import("react");
const { SavedRecordingsSection } = await import("../../../components/chat/recording/saved-recordings.tsx");
const { useRecordingStore } = await import("../../../lib/recording/recording-store.ts");
const { discardRecording } = await import("../../../components/chat/recording/discard-recording.ts");

const row = (id, over = {}) => ({
  id, purpose: "routine", source: "browser", started_at: 1_790_000_000, duration_ms: 12_000, steps: 4, images: 2, bytes: 3 * 1024 ** 2,
  recording: false, shown: 0, conversations: [], ...over,
});
let requests = [];
let answers = {};
beforeEach(() => {
  requests = [];
  Object.assign(seen, { drafts: [], toasts: [], confirms: [], agreed: true, barOpen: true });
  useRecordingStore.setState({ active: null, pending: {} });
  answers = {};
  globalThis.fetch = async (address, init = {}) => {
    const key = `${init.method ?? "GET"} ${address}`;
    requests.push(key);
    const [status, body] = answers[key] ?? [404, {}];
    return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
  };
});
const list = (rows, usable = true) => [200, { rows, bytes: rows.reduce((sum, one) => sum + one.bytes, 0), usable }];
const settle = () => new Promise((resolve) => setTimeout(resolve, 20));
const button = (view, label) => [...view.container.querySelectorAll("button")]
  .find((one) => (one.getAttribute("aria-label") ?? one.textContent.trim()).startsWith(label));

test("nothing is said where nothing waits, and one that waits goes into a new chat", async () => {
  answers["GET /api/storage/recordings?unused=true"] = list([]);
  const none = await render(h(SavedRecordingsSection, { unused: true }));
  await none.act(settle);
  assert.equal(none.container.textContent, "");
  await none.unmount();

  answers["GET /api/storage/recordings?unused=true"] = list([row("abc")]);
  answers["POST /api/recordings/abc/stop"] = [200, {}];
  const view = await render(h(SavedRecordingsSection, { unused: true }));
  await view.act(settle);
  assert.match(view.container.textContent, /Recordings you have not used.*For a routine · 4 steps · 12\.0 s · 2 images · 3 MB/s);
  await view.act(async () => { button(view, "Use in a new chat").click(); await settle(); });
  assert.deepEqual(seen.drafts, [{ fresh: true }]);
  const waiting = useRecordingStore.getState().pending.focused;
  assert.deepEqual([waiting.id, waiting.steps, waiting.saved], ["abc", 4, true]);
  assert.equal(view.container.textContent, "", "it is in a message now");

  await view.act(async () => { await discardRecording("focused", waiting); await settle(); });
  assert.equal(seen.confirms.length, 0, "it only goes back to the list");
  assert.ok(button(view, "Use in a new chat") && !requests.some((key) => key.includes("discard")));
  await view.unmount();
});

test("Storage names the conversations, and deleting asks and says what was freed", async () => {
  const used = row("abc", { shown: 3, conversations: [{ id: "c1", title: "Expenses" }, { id: "c2", title: "" }] });
  answers["GET /api/storage/recordings"] = list([used, row("def", { recording: true })]);
  let changed = 0;
  const view = await render(h(SavedRecordingsSection, { onChanged: () => { changed += 1; } }));
  await view.act(settle);
  assert.match(view.container.textContent, /Shown in Expenses, Untitled and 1 more/);
  assert.equal(view.container.querySelector("a").getAttribute("href"), "/s/c1");
  assert.match(view.container.textContent, /Recording now/, "its bar is open");

  seen.agreed = false;
  await view.act(async () => { button(view, "Delete the recording").click(); await settle(); });
  assert.match(seen.confirms[0].description, /also for the conversations that show it/);
  assert.ok(!requests.some((key) => key.startsWith("POST")));

  seen.agreed = true;
  useRecordingStore.setState({ pending: { focused: { id: "abc", steps: 4 } } });
  answers["POST /api/storage/recordings/abc/delete"] = [200, { freed: 2048, left: false }];
  answers["GET /api/storage/recordings"] = list([]);
  await view.act(async () => { button(view, "Delete the recording").click(); await settle(); });
  assert.deepEqual([seen.toasts, changed], [[["The recording is deleted. Freed 2 KB.", "info"]], 1]);
  assert.equal(useRecordingStore.getState().pending.focused, undefined, "a message can no longer name it");
  assert.equal(view.container.textContent, "");
  await view.unmount();
});

test("one whose App ended is offered at once; a refusal and a failed read are said", async () => {
  seen.barOpen = false;
  answers["GET /api/storage/recordings"] = list([row("abc", { recording: true })]);
  answers["POST /api/storage/recordings/abc/delete"] = [409, { error: "This recording goes on.", code: "recording" }];
  const view = await render(h(SavedRecordingsSection));
  await view.act(settle);
  assert.ok(button(view, "Use in a new chat"));
  await view.act(async () => { button(view, "Delete the recording").click(); await settle(); });
  assert.match(seen.toasts[0][0], /not deleted: This recording goes on\. Stop it first/);
  await view.unmount();

  answers["GET /api/storage/recordings"] = [500, { error: "broken" }];
  const failed = await render(h(SavedRecordingsSection));
  await failed.act(settle);
  assert.match(failed.container.querySelector('[role="alert"]').textContent, /Couldn't read the recordings: /);
  await failed.unmount();
});

test("with the recorder switched off a recording can only be deleted", async () => {
  answers["GET /api/storage/recordings"] = list([row("abc")], false);
  const view = await render(h(SavedRecordingsSection));
  await view.act(settle);
  assert.equal(button(view, "Use in a new chat"), undefined);
  assert.ok(button(view, "Delete the recording"));
  await view.unmount();
});
