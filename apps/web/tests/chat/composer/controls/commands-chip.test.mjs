// The Commands chip: runs a project's commands, says how they ended, and prepares a new worktree.
import assert from "node:assert/strict";
import test from "node:test";
import { installLoader } from "../../../_support/load.mjs";
import { installDom } from "../../../_support/dom.mjs";

const api = globalThis.api = { chat: { sessionId: "chat", chatKey: "chat" }, shown: null, posts: [], drafts: [], toasts: [], changed: {} };
installLoader({
  cssModules: "empty",
  replace: {
    "/lib/format-utils/toast.ts": "export const showToast = (words, options) => { globalThis.api.toasts.push([words, options?.tone]); };",
    "/lib/chat/add-to-draft.ts": "export const addToDraft = (chat, words) => { globalThis.api.drafts.push([chat, words]); };",
    "/composer/state/use-session-agent-settings.ts": "export const useSessionAgentSettings = () => ({});",
    "/components/chat/top-bar/bound-chat.tsx": "export const useBoundChat = () => globalThis.api.chat;",
    "/components/chat/top-bar/use-chat-project.ts": "export const useChatProject = () => ({ id: 'p1' });",
    "/lib/worktrees/session-worktrees.ts": "export const useBranchWorktree = () => null;",
    "/components/phone/phone-nav.ts": "export const openDetails = (id, page) => { globalThis.api.page = [id, page]; };",
    "/lib/net/ws/changes.ts": "export const useChanged = (topic, run) => { globalThis.api.changed[topic] = run; };",
    "/lib/session-store/index.ts": `const state = { composerSettingsBySession: {}, activeChatKey: "chat", currentSessionId: "chat", focusComposer() { globalThis.api.focused = true; } };
      export const useSessionStore = Object.assign((read) => read(state), { getState: () => state });`,
    "/components/right-sidebar/running/program-progress.tsx": "export const ProgramOutput = ({ output, empty }) => output ? output.blocks.map((block) => block.text).join('') : empty;",
    "/components/ui/dialog.tsx": ["Dialog", "DialogContent", "DialogHeader", "DialogTitle", "DialogDescription", "DialogFooter"]
      .map((name) => `export const ${name} = ({ children }) => children;`).join("\n"),
    "/components/ui/popover.tsx": `export const Popover = ({ children }) => children;
      export const PopoverTrigger = ({ children }) => children;
      export const PopoverContent = ({ children }) => children;`,
    "/components/ui/tooltip.tsx": "export const HoverTip = ({ children }) => children; export const TipBody = () => null;",
  },
});
installDom({ pathname: "/chat" });
const { createElement: h } = await import("react");
const { FolderChips } = await import("../../../../components/chat/composer/environment-row/folder-chips.tsx");
await import("../../../../components/chat/composer/environment-row/chips/commands-chip.tsx"); // the chip itself, which the row loads when it is needed
const { folderFacts, renderFolder } = await import("../../../_support/chat-folder.mjs");
const { dispatchChanged } = await import("../../../../lib/net/ws/change-bus.ts");
const { openProjectCommands } = await import("../../../../components/project-commands/open-commands.ts");

const command = (name, run = null) => ({ name, kind: "test", command: `npm run ${name}`, folder: "/work", source: "package.json", own: false, run });
const run = (name, over = {}) => ({ id: `r-${name}`, session_id: "chat", name, status: "running", command: `npm run ${name}`, exit_code: null,
  started_at: 1, ended_at: null, last_line: "", page: "", ...over });
const shown = (commands, over = {}) => ({ folder: "/work", worktree: false, commands, prepare: null, hidden: [], ...over });
const prepare = (over = {}) => ({ command: "npm ci", own: false, for_new: false, offer: "npm ci", source: "package-lock.json", due: true, run: null, ...over });
const wait = (ms = 20) => new Promise((done) => setTimeout(done, ms));
const reply = (body, status = 200) => new Response(JSON.stringify(body), { status });
globalThis.fetch = async (url, init) => {
  if (String(url).startsWith("/api/process/")) {
    return reply({ process: {}, from: 0, next: 4, end: 4, open: "", segments: [{ at: 0, end: 4, text: "bad\n" }] });
  }
  if (String(url).startsWith("/api/chat-folder")) { api.asked = String(url); await api.held; return folderFacts({ commands: api.shown }); }
  if (init?.method !== "POST") return reply(api.shown);
  const body = JSON.parse(init.body);
  api.posts.push(body);
  return api.answer(body);
};
const open = async (props = {}) => {
  Object.assign(api, { posts: [], drafts: [], toasts: [] });
  return renderFolder(h(FolderChips, props));
};
const chip = (view) => view.container.querySelector("[data-commands-chip]");
const row = (view, name) => view.container.querySelector(`[data-command-row="${name}"]`);
const press = (view, element) => view.act(async () => { element.click(); await wait(); });
const button = (view, words) => [...view.container.querySelectorAll("button")].find((item) => (item.getAttribute("aria-label") ?? item.textContent).includes(words));

test("a project without commands has no chip", async () => {
  api.shown = shown([]);
  const view = await open();
  try { assert.equal(chip(view), null); } finally { await view.unmount(); }
});

test("a click runs a command, and its end is told", async () => {
  api.shown = shown([command("test"), command("build")]);
  const view = await open();
  try {
    assert.match(api.asked, /\?session_id=chat$/);
    assert.equal(chip(view).dataset.commandsChip, "idle");
    api.answer = () => { api.shown = shown([command("test", run("test")), command("build")]); return reply({ ...api.shown, run: run("test") }); };
    await press(view, row(view, "test").querySelector("button"));
    assert.deepEqual(api.posts, [{ session_id: "chat", action: "run", name: "test", install: false }]);
    assert.equal(chip(view).dataset.commandsChip, "running");
    assert.ok(button(view, "Stop test"));
    api.shown = shown([command("test", run("test", { status: "failed", exit_code: 1, last_line: "2 wrong" })), command("build")]);
    await view.act(async () => { api.changed.processes(); await wait(60); });
    assert.equal(chip(view).dataset.commandsChip, "failed");
    assert.match(chip(view).textContent, /test failed/);
    assert.match(view.container.querySelector('[role="alert"]').textContent, /test: Failed \(exit code 1\) · 2 wrong/);
    assert.deepEqual(api.toasts, [["test: Failed (exit code 1)", "error"]]);
  } finally { await view.unmount(); }
});

test("the output of a failure is shown, and the agent is asked about it", async () => {
  api.shown = shown([command("test", run("test", { status: "failed", exit_code: 1 }))]);
  api.answer = (body) => reply(body.action === "question" ? { question: "Why?" } : api.shown);
  const view = await open();
  try {
    assert.deepEqual(api.toasts, [], "an end from before is not told");
    await press(view, button(view, "Output of test"));
    assert.match(view.container.textContent, /bad/);
    await press(view, button(view, "Ask the Agent"));
    assert.deepEqual(api.posts.at(-1), { session_id: "chat", action: "question", name: "test", language: "en" });
    assert.deepEqual(api.drafts, [["chat", "Why?"]]);
    assert.ok(api.focused);
  } finally { await view.unmount(); }
});

test("a new worktree is prepared from the chip, and every later one when the person says so", async () => {
  api.shown = shown([command("test")], { worktree: true, prepare: prepare() });
  const view = await open();
  try {
    assert.equal(chip(view).dataset.commandsChip, "due");
    assert.match(chip(view).textContent, /Prepare/);
    api.answer = () => reply({ ...api.shown, prepare: prepare({ for_new: true, own: true }) });
    await press(view, view.container.querySelector('[role="menuitemcheckbox"]'));
    assert.deepEqual(api.posts, [{ session_id: "chat", action: "settings", prepare: "npm ci", prepare_new: true }]);
    assert.equal(view.container.querySelector('[role="menuitemcheckbox"]').getAttribute("aria-checked"), "true");
    api.answer = () => reply({ ...api.shown, prepare: prepare({ run: run("@prepare", { status: "failed", exit_code: 7 }) }), run: run("@prepare") });
    await press(view, row(view, "@prepare").querySelector("button"));
    assert.match(view.container.textContent, /exit code 7\)\. The folder can be used all the same/);
    assert.equal(chip(view).dataset.commandsChip, "failed");
  } finally { await view.unmount(); }
});

test("a refused start says why and leaves the list", async () => {
  api.shown = shown([command("test")]);
  api.answer = () => reply({ error: "The folder x does not exist.", code: "folder_missing", detail: "x" }, 409);
  const view = await open();
  try {
    await press(view, row(view, "test").querySelector("button"));
    assert.match(view.container.querySelector('[role="alert"]').textContent, /does not exist/);
    assert.ok(row(view, "test"));
  } finally { await view.unmount(); }
});

test("/run runs a command by its name in any case, and says when there is none", async () => {
  assert.equal(openProjectCommands("test"), false, "no composer answers");
  api.shown = shown([command("test")]);
  api.answer = () => reply({ ...api.shown, run: run("test") });
  const view = await open();
  try {
    await view.act(async () => { assert.equal(openProjectCommands("TEST"), true); await wait(); });
    assert.equal(api.posts[0].name, "test");
    await view.act(async () => { openProjectCommands("nope"); await wait(); });
    assert.match(api.toasts.at(-1)[0], /no command called nope/);
  } finally { await view.unmount(); }
});

test("on the phone only what runs, failed or waits has a chip, and the list is a page", async () => {
  api.shown = shown([command("test")]);
  const view = await open({ quiet: true });
  try {
    assert.equal(chip(view), null);
    await view.act(async () => { openProjectCommands(); await wait(); });
    assert.deepEqual(api.page, ["chat", "commands"]);
    api.shown = shown([command("test", run("test"))]);
    await view.act(async () => { dispatchChanged("project_commands", null); await wait(); });
    assert.equal(chip(view).dataset.commandsChip, "running");
  } finally { await view.unmount(); }
});

test("a chat that was not sent yet uses the project picked for it", async () => {
  api.chat = { sessionId: null, chatKey: "local_1" };
  api.shown = shown([command("test")]);
  const view = await open();
  try { assert.match(api.asked, /project_id=p1&session_id=local_1$/); }
  finally { await view.unmount(); api.chat = { sessionId: "chat", chatKey: "chat" }; }
});

test("/run before the commands were read waits for them, and prepare has its name", async () => {
  api.shown = shown([command("test")], { prepare: prepare() });
  api.answer = (body) => reply({ ...api.shown, run: run(body.name) });
  let go;
  api.held = new Promise((done) => { go = done; });
  const view = await open();
  try {
    await view.act(async () => { assert.equal(openProjectCommands("test"), true); await wait(); });
    assert.deepEqual([api.posts, api.toasts], [[], []], "nothing is said about commands that are not known yet");
    await view.act(async () => { go(); await wait(); });
    assert.deepEqual(api.posts.map((body) => body.name), ["test"]);
    await view.act(async () => { openProjectCommands("prepare"); await wait(); });
    assert.equal(api.posts.at(-1).name, "@prepare");
  } finally { api.held = null; await view.unmount(); }
});
