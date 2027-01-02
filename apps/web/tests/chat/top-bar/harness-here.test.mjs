// A chat on this computer whose agent is missing, signed out, does not start or was
// removed: the notice above the composer says so before a message is sent, and the
// commands to run are shown. A kept listing is read again once for such a chat.
import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";
import { installDom, render } from "../../_support/dom.mjs";
import { installLoader, STUBS } from "../../_support/load.mjs";

const state = (globalThis.__here = { listed: [], checked: [], rows: [], cached: undefined, found: undefined, switched: [], went: [], harness: "goose", toasts: [] });
const setup = { machine: "", connect: "", install: "npm install -g goose", url: "https://example.com", signIn: "goose configure", then: "" };
const model = { id: "default", label: "Default", default: true, efforts: [] };
const goose = (fields = {}) => ({ id: "goose", provider: "goose-harness", label: "Goose", acp: true, installed: true, signedIn: true, models: [model], agents: [], signIn: { state: "unknown", command: "goose configure", then: "" }, ...fields });
const missing = goose({ installed: false, signedIn: false, models: [], signIn: undefined, setup });
const added = (fields = {}) => goose({ id: "acp-1a2b3c4d", provider: "acp-1a2b3c4d-harness", label: "通义千问", ...fields });

const Part = (name) => `export const ${name} = ({ children }) => h("div", null, children);`;
installLoader({
  stubs: { "@/lib/i18n": STUBS.i18n },
  replace: {
    "/lib/models/harness-listing.ts": `
      export { harnessQueryKey } from "./harnesses.ts";
      const state = globalThis.__here;
      export async function listHarnesses(...args) { state.listed.push(args); return state.rows; }
      export async function checkHarness(...args) { state.checked.push(args); return state.found; }
    `,
    "/lib/session-store/session-ui-snapshot.ts": "export const readCachedLocalHarnesses = () => globalThis.__here.cached; export const writeCachedLocalHarnesses = () => {};",
    "/components/chat/top-bar/bound-chat.tsx": "export const useBoundChat = () => ({ sessionId: null, chatKey: 'local_1' });",
    "/components/chat/composer/state/use-session-agent-settings.ts": "export const useSessionAgentSettings = () => ({ chat: { harness: globalThis.__here.harness } });",
    "/lib/session-store/index.ts": "export const useSessionStore = (select) => select({ conversations: {}, pendingProjectsByChat: {} });",
    "/lib/projects/list-projects.ts": `
      const listing = { current_project_id: null, projects: [{ id: "p1", is_default: true }, { id: "p2", machine_id: "box" }] };
      export const peekSessionProjects = () => listing;
      export const subscribeSessionProjects = () => () => {};
    `,
    "/lib/machines/store.ts": `
      const items = [{ id: "box", name: "The box", method: "wsl" }];
      export const useMachines = (select) => select({ items });
      export const findMachine = (all, id) => all.find((one) => one.id === id);
      export const machineKeepsFiles = (one) => one?.method === "wsl" || one?.method === "ssh";
      export const projectMachineId = (project) => project.machine_id || null;
    `,
    "/lib/format-utils/toast.ts": "export const showToast = (said) => { globalThis.__here.toasts.push(said); };",
    "/lib/agents/session-harness.ts": `
      export const ensureChatSession = async () => "s1";
      export const switchSessionHarness = async (...args) => { globalThis.__here.switched.push(args); return { data: {} }; };
      export const chooseHarnessAgent = async () => {};
    `,
    "/lib/nav/navigate.ts": "export const navigate = (path) => { globalThis.__here.went.push(path); };",
    "/lib/desktop/desktop-bridge.ts": "export const desktopBridge = () => null;",
    "/lib/tabs/center-tabs-store.ts": "export const useCenterTabs = () => null;",
    "/components/ui/dropdown-menu.tsx": `import { createElement as h } from "react";
      export const DropdownMenu = ({ children }) => h("div", null, children);
      export const DropdownMenuTrigger = ({ children }) => children;
      export const DropdownMenuContent = ({ children }) => h("div", { role: "menu" }, children);
      export const DropdownMenuItem = ({ children, onSelect, disabled }) => h("button", { type: "button", disabled, onClick: () => onSelect?.() }, children);
      export const DropdownMenuSeparator = () => h("hr");`,
    "/components/ui/copy-button.tsx": `import { createElement as h } from "react"; export const CopyButton = ({ value }) => h("button", { "data-copies": value });`,
    "/components/ui/dialog.tsx": `import { createElement as h } from "react";
      export const Dialog = ({ children }) => h("div", { role: "dialog" }, children);
      ${["DialogContent", "DialogDescription", "DialogFooter", "DialogHeader", "DialogTitle"].map(Part).join("\n")}`,
  },
});
installDom();

const { act, createElement: h } = await import("react");
globalThis.IS_REACT_ACT_ENVIRONMENT = true;
const { QueryClient, QueryClientProvider } = await import("@tanstack/react-query");
const { useHarness, useHarnessPick, harnessNote, HarnessRows } = await import("../../../components/chat/top-bar/menus/harness-menu.tsx");
const { HarnessSignInNotice } = await import("../../../components/chat/composer/harness-sign-in/harness-sign-in.tsx");
const { closeHarnessSetup } = await import("../../../components/chat/composer/harness-sign-in/harness-setup-store.ts");
const { agentName, rememberAddedNames, startProblem } = await import("../../../lib/models/harnesses.ts");

const settle = (run = () => {}) => act(async () => { run(); await new Promise((resolve) => setTimeout(resolve, 20)); });
async function open() {
  const client = new QueryClient({ defaultOptions: { queries: { gcTime: 0, retry: false } } });
  const view = await render(h(QueryClientProvider, { client }, h(HarnessSignInNotice)));
  await settle();
  return view;
}
const click = async (view, label) => {
  await settle(() => [...view.container.querySelectorAll("button")].find((one) => one.textContent === label).click());
};

beforeEach(() => {
  closeHarnessSetup();
  Object.assign(state, { listed: [], checked: [], rows: [], cached: undefined, found: undefined, switched: [], went: [], harness: "goose", toasts: [] });
});

// First: the page reads a kept listing again only once.
test("a removed agent is named, once the listing was read anew", async () => {
  state.harness = "acp-1a2b3c4d";
  state.cached = [added()];
  state.rows = [goose()];
  const view = await open();
  // The kept listing is read again for an ACP agent's chat, without a menu being opened.
  assert.equal(state.listed.length, 1);
  assert.match(view.container.textContent, /was removed from OpenProgram\. Choose another harness/);
  await view.unmount();
});

test("an agent that is not installed shows how to install it and sign in", async () => {
  state.rows = [missing];
  const view = await open();
  assert.match(view.container.textContent, /Goose is not installed on this computer\./);
  await click(view, "Show Commands");
  assert.match(view.container.textContent, /Set Up Goose/);
  const copies = [...view.container.querySelectorAll("[data-copies]")].map((one) => one.getAttribute("data-copies"));
  assert.deepEqual(copies, ["npm install -g goose", "goose configure"]);
  state.found = missing;
  await click(view, "Check Again");
  assert.equal(state.toasts.at(-1), "It was not found yet.");
  state.found = goose();
  state.rows = [goose()];
  await click(view, "Check Again");
  assert.equal(state.toasts.at(-1), "Goose is ready.");
  assert.equal(view.container.textContent, "");
  await view.unmount();
});

test("an added agent whose command is missing, or that does not start, opens its form", async () => {
  state.harness = "acp-1a2b3c4d";
  state.rows = [added({ installed: false, signedIn: false, models: [], signIn: undefined })];
  const view = await open();
  assert.match(view.container.textContent, /The command of 通义千问 was not found on this computer\./);
  await click(view, "Edit Agent");
  assert.deepEqual(state.went, ["/settings/harnesses?edit=acp-1a2b3c4d"]);
  await view.unmount();

  state.rows = [added({ checkError: "通义千问 did not start: unknown option" })];
  const again = await open();
  assert.match(again.container.textContent, /通义千问 did not start: unknown option/);
  await again.unmount();
});

test("an agent that is ready shows nothing", async () => {
  state.rows = [goose()];
  const view = await open();
  assert.equal(view.container.textContent, "");
  await view.unmount();
});

test("the Harness menu lists installed agents and leaves out ones that are not installed", async () => {
  const signedOut = goose({ id: "gemini", provider: "gemini-cli-harness", label: "Gemini CLI", installed: true, signedIn: false, models: [], signIn: undefined, setup });
  const uninstalled = goose({ id: "hermes", provider: "hermes-harness", label: "Hermes", installed: false, signedIn: false, models: [], signIn: undefined, setup });
  const client = new QueryClient({ defaultOptions: { queries: { gcTime: 0, retry: false } } });
  const view = await render(h(QueryClientProvider, { client }, h(HarnessRows, {
    state: { harness: null, harnesses: [goose(), uninstalled, signedOut], machine: null, reading: false, error: null },
    onPicked: () => {},
  })));
  const said = view.container.textContent;
  assert.match(said, /Goose/);
  assert.match(said, /Gemini CLI/);
  assert.match(said, /Set up…/);
  assert.doesNotMatch(said, /Hermes/);
  assert.doesNotMatch(said, /Install…/);
  await view.unmount();
});

test("menu notes, names and start problems", () => {
  const en = (english) => english;
  const zh = (_english, chinese) => chinese;
  assert.equal(harnessNote(missing, en), "Install…");
  assert.equal(harnessNote(added({ installed: false }), en), "Command not found…");
  assert.equal(harnessNote(added({ missingEnv: ["KEY"] }), zh), "缺少变量值");
  assert.equal(agentName("acp-9"), "9");
  rememberAddedNames([{ id: "acp-9", label: "通义千问" }, { id: "codex", label: "Not kept" }]);
  assert.equal(agentName("acp-9-harness"), "通义千问");
  assert.equal(agentName("codex"), "Codex");
  assert.equal(startProblem(added({ checkError: "通义千问 did not start: unknown option" }), zh), "通义千问 未能启动：unknown option");
  assert.equal(startProblem(added({ checkError: "X did not start: `x --acp` runs, but does not answer as an Agent Client Protocol server." }), zh),
    "通义千问 未能启动：`x --acp` 在运行，但没有作为 Agent Client Protocol 服务应答。");
});
