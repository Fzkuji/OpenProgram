// A chat's one state, the unread ones' ⌘⌥U and "Mark all as read", and the
// two-line chat row.
import assert from "node:assert/strict";
import test from "node:test";
import { dirname, join } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { build } from "esbuild";
import { parseHTML } from "linkedom";

import { installLoader } from "../../_support/load.mjs";
import { scratchDir } from "../../scratch-dir.mjs";

installLoader({
  replace: {
    "/lib/chat/transcript/message-attachments.ts": "export const parseAttachments = (text) => ({ text, attachments: [] });",
    "/lib/runtime-bridge/session/session-load.ts": "export const sendRuntimeCommand = () => true;",
  },
});

const { conversationState } = await import("../../../lib/session-store/conversation-state.ts");
const { conversationTotals } = await import("../../../lib/session-store/conversation-views.ts");
const { shortcutForKey } = await import("../../../lib/tabs/navigation/tab-shortcuts.ts");
const { defaultBindings } = await import("../../../lib/keybindings/core.ts");
const macKeys = defaultBindings({ surfaces: ["web"], platform: "mac" });
const linuxKeys = defaultBindings({ surfaces: ["web"], platform: "linux" });

const tableOf = (rows) => Object.fromEntries(rows.map((row) => [row.id, row]));

test("waiting outranks running, as on the row's marker", () => {
  assert.equal(conversationState({ status: "needs_input" }, true), "needs_input");
  assert.equal(conversationState({ unread: true }, true), "working");
  assert.equal(conversationState({ status: "needs_input", archived: true }, true), "idle");
});

test("the totals name any waiting chat; Mark all as read takes the unread ones", () => {
  assert.deepEqual([...conversationTotals({ a: { id: "a" }, b: { id: "b", status: "needs_input" } }).attention], ["b"]);
  assert.equal(conversationTotals({ a: { id: "a" }, b: { id: "b", status: "needs_input", archived: true } }).attention.size, 0);
  assert.deepEqual([...conversationTotals(tableOf([{ id: "a", unread: true }, { id: "b" }, { id: "c", unread: true, archived: true }])).unread], ["a"]);
});

test("Cmd+Option+U toggles the unread chats, whatever character Option makes of U", () => {
  const key = (k, extra = {}) => shortcutForKey({ key: k, code: "KeyU", metaKey: true, ctrlKey: false, altKey: true, shiftKey: false, ...extra }, macKeys);
  assert.deepEqual(key("¨"), { action: "toggle-activity" });
  assert.deepEqual(shortcutForKey({ key: "u", code: "KeyU", metaKey: false, ctrlKey: true, altKey: true, shiftKey: false }, linuxKeys), { action: "toggle-activity" });
  assert.equal(key("¨", { shiftKey: true }), null);
  assert.equal(key("n", { code: "KeyN" }), null, "other Option chords stay free");
});

test("the shortcut shows only the unread chats, then all; the choice does not outlive the visit", async () => {
  const store = new Map([["recents_view", JSON.stringify({ activity: true, show: "unread" })]]);
  const events = new EventTarget();
  globalThis.window = Object.assign(events, {
    localStorage: { getItem: (k) => store.get(k) ?? null, setItem: (k, v) => store.set(k, v) },
  });
  try {
    const view = await import("../../../lib/prefs/recents-view.ts");
    assert.equal(view.getRecentsView().show, "all");
    assert.equal("activity" in view.getRecentsView(), false, "the bell's view is gone, also where it was left on");
    view.toggleUnread();
    assert.equal(view.getRecentsView().show, "unread");
    view.toggleUnread();
    assert.equal(view.getRecentsView().show, "all");
  } finally {
    delete globalThis.window;
  }
});

test("a two-line row is the chat row with the project and the time", async () => {
  const web = dirname(fileURLToPath(new URL("../../../package.json", import.meta.url)));
  const dir = scratchDir(web, "sidebar-activity");
  await build({
    absWorkingDir: web,
    stdin: { contents: "export {ConvRow, sameConvRow} from './components/sidebar/sessions/conv-item';", resolveDir: web },
    bundle: true, format: "esm", platform: "node", packages: "external", jsx: "automatic",
    outfile: join(dir, "test.mjs"), tsconfig: join(web, "tsconfig.json"), loader: { ".css": "empty" },
  });
  const { window } = parseHTML("<html><body></body></html>");
  window.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
  window.location ??= new URL('http://127.0.0.1/');
  Object.assign(globalThis, {
    window, document: window.document, HTMLElement: window.HTMLElement, customElements: window.customElements,
    localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    requestAnimationFrame: (fn) => setTimeout(fn, 0), IS_REACT_ACT_ENVIRONMENT: true,
  });
  const { act, createElement } = await import("react");
  const { createRoot } = await import("react-dom/client");
  const { ConvRow, sameConvRow } = await import(pathToFileURL(join(dir, "test.mjs")));
  const noop = () => {};
  const activity = { project: "Weather widget", time: "2m ago" };
  const props = {
    conv: { id: "a", title: "Fix forecast", status: "needs_input" }, label: "Fix forecast", active: false, running: false, groups: [],
    onClick: noop, onRename: noop, onAutoRename: noop, onTogglePin: noop, onToggleArchive: noop, onMoveToGroup: noop,
    onCopyLink: noop, onExport: noop, onDelete: noop, activity,
  };
  const host = document.createElement("div");
  document.body.append(host);
  const root = createRoot(host);
  try {
    await act(async () => root.render(createElement(ConvRow, props)));
    assert.match(host.textContent, /Fix forecast/);
    assert.match(host.textContent, /Weather widget/);
    assert.match(host.textContent, /2m ago/);
  } finally {
    await act(async () => root.unmount());
    host.remove();
  }
  assert.equal(sameConvRow(props, { ...props, activity: { ...activity } }), true);
  assert.equal(sameConvRow(props, { ...props, activity: { ...activity, time: "3m ago" } }), false);
  assert.equal(sameConvRow(props, { ...props, activity: undefined }), false);
});
