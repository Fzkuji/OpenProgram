// Show once: the App's browser is recorded for a new chat, and what the bar
// reports reaches that chat; also when the App or the bar ended before.
import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

const seen = { drafts: [], tabs: [], toasts: [], bars: [], barOpen: true, opens: true, builtin: [{ id: "workflow_recording", enabled: true }] };
globalThis.__showOnce = seen;
let finished = null;
const bridge = {
  platform: "win32",
  recording: {
    browser: true,
    barOpen: async () => seen.barOpen,
    openBar: async (options) => { seen.bars.push(options); return seen.opens; },
    askStop: async () => { seen.stops += 1; return true; },
    onFinished: (cb) => { finished = cb; return () => {}; },
  },
};
globalThis.__bridge = bridge;
const pass = "({children})=>children";
installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/lib/desktop/bridge/bridge-api": "export const desktopBridge = () => globalThis.__bridge;",
    "@/lib/desktop/use-desktop-bridge": "export const useDesktopBridge = () => globalThis.__bridge;",
    "@/lib/net/application-list": "export const useApplicationList = () => ({ builtin: globalThis.__showOnce.builtin });",
    "@/lib/tabs/navigation/open-session": "export const openNewChat = (options) => { globalThis.__showOnce.drafts.push(options); return options.draft ?? 'draft-7'; }; export const openSession = () => {};",
    "@/lib/tabs/center-tabs-store": "export const useCenterTabs = { getState: () => ({ openWebTab: (url) => globalThis.__showOnce.tabs.push(url) }) };",
    "@/lib/format-utils/toast": "export const showToast = (message) => globalThis.__showOnce.toasts.push(message);",
    "@/lib/access/open-permissions-settings": "export const currentReturnPath = () => '/'; export const openPermissionsSettings = () => false;",
    "@/lib/routines/routines": `
      import { create } from "zustand";
      export const useRoutines = create((set) => ({ showOnce: false, setShowOnce: (showOnce) => set({ showOnce }) }));`,
  },
  replace: {
    "/components/ui/dialog.tsx": `export const Dialog=({open,children})=>open?children:null; export const DialogContent=${pass}; export const DialogHeader=DialogContent, DialogTitle=DialogContent, DialogDescription=DialogContent, DialogFooter=DialogContent;`,
    "/components/ui/confirm-dialog.tsx": "export const confirmAction = async () => globalThis.__showOnce.agreed;",
    "/components/ui/select.tsx": "export const SimpleSelect=()=>null;",
    "/components/ui/switch.tsx": "export const Switch=()=>null;",
  },
});
installDom();

const { createElement: h } = await import("react");
const { ShowOnceButton, startAddress } = await import("../../components/routines/show-once.tsx");
const { useRecordingStore, startRecording } = await import("../../lib/recording/recording-store.ts");
const { discardRecording } = await import("../../components/chat/recording/discard-recording.ts");
const { useRoutines } = await import("@/lib/routines/routines");

let requests = [];
let answers = {};
globalThis.fetch = async (url, init = {}) => {
  const key = `${init.method ?? "GET"} ${url}`;
  requests.push([key, init.body ? JSON.parse(init.body) : undefined]);
  const queue = answers[key];
  const [status, body] = (Array.isArray(queue?.[0]) ? queue.shift() : queue) ?? [200, {}];
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
};
const STARTED = [200, { id: "abc", max_seconds: 600 }];
const settle = () => new Promise((resolve) => setTimeout(resolve, 10));
const button = (view, label) => [...view.container.querySelectorAll("button")].find((node) => node.textContent.trim() === label);

beforeEach(() => {
  requests = [];
  answers = {};
  Object.assign(seen, { drafts: [], tabs: [], toasts: [], bars: [], barOpen: true, opens: true, stops: 0 });
  useRecordingStore.setState({ active: null, pending: {} });
});

test("an address is taken as it is typed, and nothing but a web page", () => {
  assert.equal(startAddress(" shop.example/new "), "https://shop.example/new");
  assert.equal(startAddress("http://localhost:3000"), "http://localhost:3000/");
  assert.equal(startAddress("localhost:3000/a"), "http://localhost:3000/a", "a program on this computer rarely has a certificate");
  for (const wrong of ["", "  ", "file:///etc/passwd", "ftp://a.example", "two words"]) assert.equal(startAddress(wrong), "");
});

test("a task is shown once from the dialog, and its steps wait in the new chat", async () => {
  answers["POST /api/recordings"] = STARTED;
  const view = await render(h(ShowOnceButton));
  await view.act(async () => { button(view, "Show a task once…").click(); await settle(); });
  assert.match(view.container.textContent, /Passwords, one-time codes, card numbers/);
  const field = view.container.querySelector("#show-once-address");
  const props = field[Object.keys(field).find((key) => key.startsWith("__reactProps"))];
  await view.act(async () => { props.onChange({ target: { value: "shop.example" } }); });
  await view.act(async () => {
    view.container.querySelector("form").dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true }));
    await settle();
  });
  assert.deepEqual(requests.find(([key]) => key === "POST /api/recordings")[1], { purpose: "routine", source: "browser" });
  assert.equal(seen.bars[0].browser, true);
  assert.deepEqual([seen.drafts, seen.tabs], [[{ fresh: true }], ["https://shop.example/"]]);
  await view.act(async () => { button(view, "Stop recording").click(); await settle(); });
  assert.equal(seen.stops, 1, "the page can stop it too, without a pointer on the bar");

  const summary = { id: "abc", steps: 4, images: 1, duration_ms: 9 };
  await view.act(async () => { finished({ id: "abc", summary }); await settle(); });
  assert.deepEqual(seen.drafts.at(-1), { draft: "draft-7" }, "back to the chat it is for");
  assert.deepEqual(useRecordingStore.getState().pending.focused, summary);
  assert.equal(button(view, "Show a task once…").disabled, false);
  await view.unmount();
});

test("the button opens when another part of the App asks, and is absent without the desktop App or the recorder", async () => {
  useRoutines.getState().setShowOnce(true);
  const view = await render(h(ShowOnceButton));
  await view.act(settle);
  assert.ok(view.container.querySelector("#show-once-address"));
  assert.equal(useRoutines.getState().showOnce, false);
  await view.unmount();
  globalThis.__bridge = null;
  const web = await render(h(ShowOnceButton));
  assert.equal(web.container.querySelector("button"), null);
  await web.unmount();
  globalThis.__bridge = bridge;
  seen.builtin = [{ id: "workflow_recording", enabled: false }];
  const off = await render(h(ShowOnceButton));
  assert.equal(off.container.querySelector("button"), null);
  await off.unmount();
  seen.builtin = [{ id: "workflow_recording", enabled: true }];
});

test("a recording an ended App left behind is stopped; one with a bar is not", async () => {
  const taken = [409, { error: "Another recording is in progress.", active: "old" }];
  seen.barOpen = false;
  answers["POST /api/recordings"] = [taken];
  answers["POST /api/recordings/old/stop"] = [200, { id: "old", steps: 3, images: 0, duration_ms: 5 }];
  assert.equal(await startRecording("focused", { mic: false, browser: () => { throw new Error("nothing new starts"); } }), null);
  assert.equal(useRecordingStore.getState().pending.focused.id, "old", "what was recorded is offered first");
  assert.deepEqual([seen.drafts, seen.bars.length], [[{ fresh: true }], 0]);
  assert.match(seen.toasts[0], /Its 3 steps wait in this chat/);
  requests = [];
  answers["POST /api/recordings"] = [taken, STARTED];
  answers["POST /api/recordings/old/stop"] = [200, { id: "old", steps: 0, images: 0, duration_ms: 5 }];
  assert.equal(await startRecording("focused", { mic: false, browser: () => "d" }), null);
  assert.ok(requests.some(([key]) => key === "POST /api/recordings/old/stop"));
  requests = [];
  answers["POST /api/recordings"] = [taken];
  seen.barOpen = true;
  assert.match((await startRecording("focused", { mic: false, browser: () => "d" })).message, /in progress/);
  assert.ok(!requests.some(([key]) => key.includes("/stop")));
});

test("a recording taken out of the composer is deleted, after a question", async () => {
  const waiting = { id: "abc", steps: 4, images: 1, duration_ms: 9 };
  useRecordingStore.setState({ pending: { focused: waiting } });
  seen.agreed = false;
  await discardRecording("focused", waiting);
  assert.deepEqual([useRecordingStore.getState().pending.focused, requests], [waiting, []]);
  seen.agreed = true;
  await discardRecording("focused", waiting);
  assert.equal(useRecordingStore.getState().pending.focused, undefined);
  assert.deepEqual([requests.map(([key]) => key), seen.toasts], [["POST /api/recordings/abc/discard"], []]);
  answers["POST /api/recordings/abc/discard"] = [500, {}];
  await discardRecording("focused", waiting);
  assert.match(seen.toasts[0], /were not deleted/);
});

test("no bar means no recording and no new chat", async () => {
  answers["POST /api/recordings"] = STARTED;
  seen.opens = false;
  const failed = await startRecording("focused", { mic: false, browser: () => { throw new Error("no chat is opened"); } });
  assert.match(failed.message, /bar could not open/);
  assert.ok(requests.some(([key]) => key === "POST /api/recordings/abc/discard"));
  assert.equal(useRecordingStore.getState().active, null);
});

test("a bar that closed by itself keeps the steps; an empty recording says so; a discarded one says nothing", async () => {
  const running = () => useRecordingStore.setState({ active: { id: "abc", composer: "focused", chat: "draft-7" }, pending: {} });
  running();
  answers["POST /api/recordings/abc/stop"] = [200, { id: "abc", steps: 2, images: 0, duration_ms: 5 }];
  finished({ id: "abc", summary: null, error: "The recording bar closed." });
  await settle();
  assert.equal(useRecordingStore.getState().pending.focused.steps, 2);
  running();
  finished({ id: "abc", summary: { id: "abc", steps: 0, images: 0, duration_ms: 5 } });
  await settle();
  assert.match(seen.toasts[0], /Nothing was done/);
  running();
  finished({ id: "abc", summary: null });
  await settle();
  assert.deepEqual([useRecordingStore.getState().pending.focused, seen.toasts.length], [undefined, 1]);
});
