import assert from "node:assert/strict";
import test from "node:test";
import { installLoader } from "../../../_support/load.mjs";
import { installDom } from "../../../_support/dom.mjs";

globalThis.boundChat = { sessionId: "chat", chatKey: "chat" };
globalThis.previewApi = { found: [], previews: [], started: [], stopped: [], opened: [] };
installLoader({
  cssModules: "empty",
  replace: {
    "/lib/execution/web-preview.ts": `
      const api = globalThis.previewApi;
      export const stopWithDraft = (key, left = false) => { api.followed = key; api.left = left; };
      export const followKeptDrafts = () => {};
      export const previewErrorText = (failure) => failure.message;
      export const readWebPreviews = async (_id, find) => ({ previews: api.previews, ...(find ? { found: api.found } : {}) });
      export const startWebPreview = async (id, name, options) => { api.started.push(name); api.asked = { id, ...options }; api.previews = [api.next]; if (api.held) await api.held; return { preview: { ...api.next, url: "", status: "starting" } }; };
      export const openWebPreview = (_id, preview) => api.opened.push(preview.url);
      export const reachesPreviews = () => true;`,
    "/lib/format-utils/toast.ts": "export const showToast = (words) => { (globalThis.toasts ??= []).push(words); };",
    "/lib/net/execution/process-client.ts": `export const stopProcess = async (id) => { globalThis.previewApi.stopped.push(id); globalThis.previewApi.previews = []; };`,
    "/lib/desktop/bridge/bridge-api.ts": "export const desktopBridge = () => ({});",
    "/components/chat/top-bar/bound-chat.tsx": `export const useBoundChat = () => globalThis.boundChat;`,
    "/components/ui/confirm-dialog.tsx": "export const chooseAction = async (request) => { globalThis.previewApi.question = request; return globalThis.previewApi.answer; };",
    "/lib/session-store/index.ts": "export const useSessionStore = (read) => read({ pendingProjectsByChat: { local_1: 'p1' } });",
    "/components/project-commands/use-chat-folder.ts": "export const useChatFolder = () => { const chat = globalThis.boundChat.chatKey; return { target: { session_id: chat }, chat, place: '' }; };",
    "/composer/state/use-session-agent-settings.ts": "export const useSessionAgentSettings = () => ({});",
    "/components/ui/popover.tsx": `export const Popover = ({ children }) => children;
      export const PopoverTrigger = ({ children }) => children;
      export const PopoverContent = ({ children }) => children;`,
    "/components/ui/tooltip.tsx": "export const HoverTip = ({ children }) => children; export const TipBody = () => null;",
  },
});
installDom({ pathname: "/chat" });
const { createElement: h } = await import("react");
const { FolderChips } = await import("../../../../components/chat/composer/environment-row/folder-chips.tsx");
await import("../../../../components/chat/composer/environment-row/chips/preview-chip.tsx"); // the chip itself, which the row loads when it is needed
const { folderFacts, renderFolder, settleFolder } = await import("../../../_support/chat-folder.mjs");
globalThis.fetch = async () => folderFacts({ previews: { previews: globalThis.previewApi.previews, found: globalThis.previewApi.found } });
const api = globalThis.previewApi;
const dev = { name: "dev", command: "npm run dev", folder: "/work", port: 5173, install: "", source: "package.json" };
const bare = { ...dev, install: "npm install" };
const wait = () => new Promise(done => setTimeout(done, 20));
const running = { id: "p1", name: "dev", command: "npm run dev", folder: "/work", url: "http://localhost:5173/",
  status: "ready", exit_code: null, last_line: "" };
const button = (view, text) => [...view.container.querySelectorAll("button")].find(item => item.textContent.includes(text));

test("a project without a command that serves it has no chip", async () => {
  const view = await renderFolder(h(FolderChips));
  try { assert.equal(view.container.querySelector("[data-preview-chip]"), null); }
  finally { await view.unmount(); }
});

test("a click starts the command, the page opens once it answers, and the server is stopped from the menu", async () => {
  Object.assign(api, { found: [dev], previews: [], next: running });
  const view = await renderFolder(h(FolderChips));
  try {
    assert.equal(view.container.querySelector("[data-preview-chip]").dataset.previewChip, "idle");
    await view.act(async () => { button(view, "npm run dev").click(); await new Promise(done => setTimeout(done, 20)); });
    assert.deepEqual([api.started, api.opened], [["dev"], ["http://localhost:5173/"]]);
    assert.equal(view.container.querySelector("[data-preview-chip]").dataset.previewChip, "ready");
    await view.act(async () => { button(view, "Stop the server").click(); await new Promise(done => setTimeout(done, 20)); });
    assert.deepEqual(api.stopped, ["p1"]);
    assert.ok(button(view, "npm run dev"));
  } finally { await view.unmount(); }
});

test("a server that ended says why and how to install what is missing", async () => {
  Object.assign(api, { found: [bare], previews: [{ ...running, url: "", status: "failed", exit_code: 1, last_line: "vite not found" }] });
  const view = await renderFolder(h(FolderChips));
  try { assert.match(view.container.querySelector('[role="alert"]').textContent, /exit code 1.*vite not found.*npm install/); }
  finally { await view.unmount(); }
});

test("missing dependencies are installed only after the user agrees", async () => {
  Object.assign(api, { found: [bare], previews: [], next: { ...running, installs: true }, started: [], answer: "cancel" });
  const view = await renderFolder(h(FolderChips));
  try {
    const click = () => view.act(async () => { button(view, "npm run dev").click(); await wait(); });
    await click();
    assert.match(api.question.description, /npm install.*\/work/);
    assert.deepEqual(api.started, [], "Cancel starts nothing");
    api.answer = "alternate";
    await click();
    assert.equal(api.asked.install, false);
    await view.act(async () => { button(view, "Stop the server").click(); await wait(); });
    api.answer = "confirm";
    await click();
    assert.equal(api.asked.install, true);
  } finally { await view.unmount(); }
});

test("a chat that was not sent yet previews the project picked for it", async () => {
  globalThis.boundChat = { sessionId: null, chatKey: "local_1" };
  Object.assign(api, { found: [dev], previews: [], next: running, started: [], followed: null });
  const view = await renderFolder(h(FolderChips));
  try {
    await view.act(async () => { button(view, "npm run dev").click(); await wait(); });
    assert.deepEqual([api.asked.id, api.asked.projectId], ["local_1", "p1"]);
    assert.equal(api.followed, "local_1", "its server stops when the chat is discarded");
  } finally { await view.unmount(); globalThis.boundChat = { sessionId: "chat", chatKey: "chat" }; }
});

test("a draft that is left before its server's start is answered is followed all the same", async () => {
  let answer;
  globalThis.boundChat = { sessionId: null, chatKey: "local_1" };
  Object.assign(api, { found: [dev], previews: [], next: running, started: [], followed: null, held: new Promise((done) => { answer = done; }) });
  const view = await renderFolder(h(FolderChips));
  try {
    await view.act(async () => { button(view, "npm run dev").click(); await wait(); });
    assert.equal(api.followed, null);
    await view.unmount();
    answer();
    await wait();
    assert.deepEqual([api.followed, api.left], ["local_1", true]);
  } finally { api.held = null; globalThis.boundChat = { sessionId: "chat", chatKey: "chat" }; }
});

test("an answer that comes after a switch does not reach the next chat's menu", async () => {
  Object.assign(api, { found: [dev], previews: [], next: running, started: [], opened: [] });
  const view = await renderFolder(h(FolderChips));
  const start = async () => {
    let answer, refuse;
    api.held = new Promise((resolve, reject) => { answer = resolve; refuse = reject; });
    globalThis.boundChat = { sessionId: "chat", chatKey: "chat" };
    api.previews = [];
    await view.rerender(h(FolderChips, { key: "same" }));
    await settleFolder(view);
    await view.act(async () => { button(view, "npm run dev").click(); await wait(); });
    globalThis.boundChat = { sessionId: "other", chatKey: "other" };
    api.previews = [];
    await view.rerender(h(FolderChips, { key: "same" }));
    await settleFolder(view);
    return { answer, refuse };
  };
  try {
    const first = await start();
    await view.act(async () => { first.answer(); await wait(); });
    assert.equal(view.container.querySelector("[data-preview-chip]").dataset.previewChip, "idle");
    assert.equal(button(view, "Stop the server"), undefined);
    assert.ok(!button(view, "npm run dev").className.includes("pointer-events-none"), "the other chat can start its own");
    const second = await start();
    await view.act(async () => { second.refuse(new Error("the port is taken")); await wait(); });
    assert.doesNotMatch(view.container.textContent, /the port is taken/);
    assert.deepEqual(globalThis.toasts, ["the port is taken"]);
  } finally {
    api.held = null;
    globalThis.boundChat = { sessionId: "chat", chatKey: "chat" };
    await view.unmount();
  }
});
