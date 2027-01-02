// The files a folder brings: the notice above the message box, the review with its answers, and the project's page.
import assert from "node:assert/strict";
import test from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom } from "../_support/dom.mjs";

const api = globalThis.api = { chat: "chat", settings: {}, changed: {} };
installLoader({
  cssModules: "empty",
  stubs: { "@/lib/i18n": STUBS.i18n },
  replace: {
    "/lib/net/ws/changes.ts": "export const useChanged = (topic, run) => { globalThis.api.changed[topic] = run; };",
    "/components/project-commands/use-chat-folder.ts": "export const useChatFolder = () => ({ target: { session_id: globalThis.api.chat }, chat: globalThis.api.chat, place: '' });",
    "/composer/state/use-session-agent-settings.ts": "export const useSessionAgentSettings = () => ({ chat: globalThis.api.settings });",
    "/components/ui/dialog.tsx": ["Dialog", "DialogContent", "DialogHeader", "DialogTitle", "DialogDescription", "DialogFooter"]
      .map((name) => `export const ${name} = ({ children }) => children;`).join("\n"),
    "/components/ui/checkbox.tsx": "import { createElement as h } from 'react'; export const Checkbox = ({ checked, onCheckedChange, ...rest }) => h('button', { role: 'checkbox', 'aria-checked': String(checked), onClick: () => onCheckedChange(!checked), ...rest });",
    "/components/ui/switch.tsx": "import { createElement as h } from 'react'; export const Switch = ({ checked, onCheckedChange, ...rest }) => h('button', { role: 'switch', 'aria-checked': String(checked), onClick: () => onCheckedChange(!checked), ...rest });",
    "/components/ui/disclosure-motion.tsx": "export const MotionDrawer = ({ open, children }) => open ? children : null;",
  },
});
installDom({ pathname: "/chat" });
const { createElement: h } = await import("react");
const { FolderNotice } = await import("../../components/folder-trust/folder-notice.tsx");
await import("../../components/folder-trust/folder-trust-notice.tsx"); // the notice itself, which is loaded when it is needed
const { folderFacts, renderFolder } = await import("../_support/chat-folder.mjs");
const { dispatchChanged } = await import("../../lib/net/ws/change-bus.ts");
const { FolderTrustRow } = await import("../../components/folder-trust/folder-trust-row.tsx");
const { CommandsSection } = await import("../../components/projects/commands-section.tsx");
const { openFolderReview } = await import("../../lib/projects/open-folder-review.ts");

const file = (path, over = {}) => ({ path, kind: "instructions", sha256: `sha-${path}`, size: 9, text: `text of ${path}`, cut: false, changed: false, ...over });
const review = (over = {}) => ({ folder: "/work", state: "ask", by: "", pending: [], agreed: [], ...over });
const wait = () => new Promise((done) => setTimeout(done, 10));
globalThis.fetch = async (url, init) => {
  const path = String(url);
  if (path.includes("&file=")) return new Response(JSON.stringify({ ...api.shown.pending[0], text: "all of it", cut: false }), { status: 200 });
  if (init?.method === "POST") {
    api.posts.push(JSON.parse(init.body));
    return new Response(JSON.stringify(api.after ?? api.shown), { status: 200 });
  }
  api.asked = path;
  if (path.startsWith("/api/chat-folder")) return folderFacts({ trust: api.fails ? null : api.shown });
  if (api.fails) return new Response(JSON.stringify({ error: "no disk" }), { status: 503 });
  return new Response(JSON.stringify(path.startsWith("/api/project-commands") ? api.commands : api.shown), { status: 200 });
};
const open = async (element) => {
  Object.assign(api, { posts: [], after: null });
  return renderFolder(element);
};
const press = (view, words) => view.act(async () => {
  [...view.container.querySelectorAll("button")].find((item) => (item.getAttribute("aria-label") ?? item.textContent).includes(words)).click();
  await wait();
});

test("a folder with nothing to run asks nothing", async () => {
  api.shown = review();
  const view = await open(h(FolderNotice));
  try { assert.equal(view.container.textContent, ""); } finally { await view.unmount(); }
});

test("the files are seen first, and only the chosen ones are agreed to as they were shown", async () => {
  api.shown = review({ pending: [file("AGENTS.md"), file(".mcp.json", { kind: "servers" })] });
  const view = await open(h(FolderNotice));
  try {
    assert.match(view.container.textContent, /brings 2 files .* not used until you agree/);
    await press(view, "Review Files");
    assert.match(view.container.textContent, /text of AGENTS\.md/);
    assert.match(view.container.textContent, /MCP servers to start/);
    await press(view, "Use .mcp.json");
    api.after = review({ agreed: ["AGENTS.md"] });
    await press(view, "Use 1 of 2");
    assert.deepEqual(api.posts, [{ session_id: "chat", answer: "files", files: { "AGENTS.md": "sha-AGENTS.md" }, declined: { ".mcp.json": "sha-.mcp.json" } }]);
    assert.equal(view.container.textContent, "", "answered: neither the notice nor the review");
  } finally { await view.unmount(); }
});

test("put aside, the notice comes back for another file", async () => {
  api.shown = review({ folder: "/aside", pending: [file("AGENTS.md")] });
  const view = await open(h(FolderNotice));
  try {
    await press(view, "Not Now");
    assert.equal(view.container.textContent, "");
    api.shown = review({ folder: "/aside", pending: [file("AGENTS.md", { sha256: "new", changed: true })] });
    await view.act(async () => { dispatchChanged("folder_trust", null); await wait(); });
    assert.match(view.container.textContent, /AGENTS\.md has changed since you agreed/);
    assert.deepEqual(api.posts, [], "putting it aside is no answer");
  } finally { await view.unmount(); }
});

test("the outside agent of the chat is asked about, and that it does not start is said", async () => {
  api.settings = { harness: "opencode", provider: "opencode-harness" };
  api.shown = review({ folder: "/engine", starts: false, pending: [file("opencode.json", { kind: "settings" })] });
  const view = await open(h(FolderNotice));
  try {
    assert.match(api.asked, /engine=opencode-harness/);
    assert.match(view.container.textContent, /OpenCode does not start in this folder before that/);
  } finally { await view.unmount(); api.settings = {}; }
});

test("/trust shows what holds and changes it, also with nothing waiting", async () => {
  assert.equal(openFolderReview("chat"), false, "no composer answers");
  api.shown = review({ state: "all", by: "update" });
  const view = await open(h(FolderNotice));
  try {
    await view.act(async () => { assert.equal(openFolderReview("chat"), true); await wait(); });
    assert.match(view.container.textContent, /in use before files were reviewed/);
    await press(view, "Never Use Them");
    assert.deepEqual(api.posts, [{ session_id: "chat", answer: "off" }]);
  } finally { await view.unmount(); }
});

test("without a review of new folders the hooks of the project are still answered for", async () => {
  api.shown = review({ folder: "/hooks", by: "setting", pending: [file(".openprogram/hooks.json", { kind: "settings" })] });
  const view = await open(h(FolderNotice));
  try {
    await press(view, "Review Files");
    await press(view, "Use These Files");
    assert.deepEqual(api.posts.at(-1).files, { ".openprogram/hooks.json": "sha-.openprogram/hooks.json" });
  } finally { await view.unmount(); }
  for (const [over, said] of [[{ pending: [file(".openprogram/hooks.json")] }, /hooks, which wait for your review/],
    [{ agreed: [".openprogram/hooks.json"] }, /hooks as you agreed/], [{ state: "off", declined: [".openprogram/hooks.json"] }, /hooks, as you chose/],
    [{ state: "all" }, /the files of every folder are used\./]]) {
    api.shown = review({ by: "setting", ...over });
    const row = await open(h(FolderTrustRow, { target: { project_id: "p" } }));
    try { assert.match(row.container.textContent, said); } finally { await row.unmount(); }
  }
});

test("the project's page says what holds, and nothing for a folder without such files", async () => {
  api.shown = review({ pending: [file("AGENTS.md")] });
  const view = await open(h(FolderTrustRow, { target: { project_id: "p" } }));
  try { assert.match(view.container.textContent, /1 file waits for your review/); } finally { await view.unmount(); }
  api.shown = review();
  const empty = await open(h(FolderTrustRow, { target: { project_id: "p" } }));
  try { assert.equal(empty.container.textContent, ""); } finally { await empty.unmount(); }
});

test("commands are added, hidden and shown again, and the preparation is set, on the project's page", async () => {
  const command = (name, own) => ({ name, kind: "test", command: `npm run ${name}`, folder: "/work", source: own ? "" : "package.json", own, run: null });
  api.commands = { folder: "/work", worktree: false, commands: [command("test", false), command("Deploy", true)], hidden: ["lint"],
    prepare: { command: "npm ci", own: false, for_new: false, offer: "npm ci", source: "package-lock.json", due: false, run: null } };
  api.shown = api.commands;
  const view = await open(h(CommandsSection, { projectId: "p" }));
  const type = (input, value) => view.act(async () => {
    const props = input[Object.keys(input).find((key) => key.startsWith("__reactProps"))];
    props.onChange({ target: { value } });
    await wait();
  });
  try {
    await press(view, "Hide test");
    await press(view, "Remove Deploy");
    await press(view, "Show Again");
    await view.act(async () => { view.container.querySelector('[role="switch"]').click(); await wait(); });
    assert.deepEqual(api.posts, [
      { project_id: "p", action: "remove", name: "test" }, { project_id: "p", action: "remove", name: "Deploy" },
      { project_id: "p", action: "settings", hidden: [] }, { project_id: "p", action: "settings", prepare: "npm ci", prepare_new: true }]);
    await press(view, "Add Command");
    await type(view.container.querySelector('input[aria-label="Name"]'), "Check");
    await type(view.container.querySelector('input[aria-label="Command"]'), "make check");
    await view.act(async () => {
      const form = view.container.querySelector("form");
      form[Object.keys(form).find((key) => key.startsWith("__reactProps"))].onSubmit({ preventDefault() {} });
      await wait();
    });
    assert.deepEqual(api.posts.at(-1), { project_id: "p", action: "save", name: "Check", command: "make check", folder: "", replaces: "" });
  } finally { await view.unmount(); }
});

test("a command of a folder below the project keeps its folder and its lines when it is edited", async () => {
  api.commands = { folder: "/work", worktree: false, hidden: [], prepare: null, commands: [
    { name: "web: test", kind: "test", command: "a\nb", folder: "/work/web", below: "web", source: "package.json", own: false, run: null }] };
  api.shown = api.commands;
  const view = await open(h(CommandsSection, { projectId: "p" }));
  try {
    assert.match(view.container.textContent, /in web/);
    await press(view, "Edit web: test");
    assert.equal(view.container.querySelector('textarea[aria-label="Command"]').value, "a\nb");
    await view.act(async () => {
      const form = view.container.querySelector("form");
      form[Object.keys(form).find((key) => key.startsWith("__reactProps"))].onSubmit({ preventDefault() {} });
      await wait();
    });
    assert.deepEqual(api.posts.at(-1), { project_id: "p", action: "save", name: "web: test", command: "a\nb", folder: "web", replaces: "web: test" });
  } finally { await view.unmount(); }
});

test("a long file is shown as a whole, and hidden characters are pointed out", async () => {
  api.shown = review({ pending: [file("AGENTS.md", { cut: true, marked: true })] });
  const view = await open(h(FolderNotice));
  try {
    await press(view, "Review Files");
    assert.match(view.container.textContent, /not visible to you/);
    assert.match(view.container.textContent, /Only the beginning is shown/);
    await press(view, "Show All of It");
    assert.match(view.container.textContent, /all of it/);
    assert.doesNotMatch(view.container.textContent, /Only the beginning/);
  } finally { await view.unmount(); }
});

test("/trust says why the files cannot be read, and reads them again", async () => {
  api.fails = true;
  const view = await open(h(FolderNotice));
  try {
    await view.act(async () => { openFolderReview("chat"); await wait(); });
    assert.match(view.container.textContent, /could not be read: .*no disk|could not be read/);
    api.fails = false;
    api.shown = review({ agreed: ["AGENTS.md"], declined: ["sub/AGENTS.md"] });
    await press(view, "Try Again");
    assert.match(view.container.textContent, /1 file is used as you agreed\. 1 file is left out/);
    assert.match(view.container.textContent, /sub\/AGENTS\.md · not used/);
  } finally { api.fails = false; await view.unmount(); }
});

test("a script says what names it, and a folder on another computer where it is", async () => {
  api.settings = { harness: "claude-code", provider: "claude-code-harness" };
  api.shown = review({ folder: "/srv/app", computer: "The box", engine: "claude-code-harness", partial: true, starts: true,
    pending: [file("hooks/a.sh", { kind: "script", named_by: [".claude/settings.json"] })] });
  const view = await open(h(FolderNotice));
  try {
    assert.doesNotMatch(view.container.textContent, /does not start/);
    await press(view, "Review Files");
    assert.match(view.container.textContent, /Script that is run · named by \.claude\/settings\.json, not used without it/);
    assert.match(view.container.textContent, /\/srv\/app on The box/);
    assert.match(view.container.textContent, /too large to be looked through/);
    api.after = review({ folder: "/srv/app", computer: "The box" });
    await press(view, "Never Use Them");
  } finally { await view.unmount(); api.settings = {}; }
  const { reviewWords } = await import("../../lib/projects/folder-trust.ts");
  const words = (value) => reviewWords(value, (en) => en);
  assert.match(words(review({ computer: "The box" })), /when an outside agent works there/);
  assert.match(words(review({ computer: "The box", engine: "claude-code-harness" })), /no such files/);
});
