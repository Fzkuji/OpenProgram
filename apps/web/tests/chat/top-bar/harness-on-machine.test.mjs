// A chat whose project is on a WSL distribution or an SSH host: the harnesses
// listed are those of that machine, a missing one opens the commands to run
// there, and the notice above the composer says what is missing where.
import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";
import { installDom, render } from "../../_support/dom.mjs";
import { installLoader, STUBS } from "../../_support/load.mjs";

const state = (globalThis.__onMachine = { listed: [], checked: [], rows: [], found: undefined, switched: [], harness: "codex", toasts: [] });
const setup = { machine: "The box", connect: "wsl -d Ubuntu", install: "npm install -g @openai/codex", url: "https://example.com/codex", signIn: "codex login", then: "" };
const codex = (fields = {}) => ({ id: "codex", provider: "codex-harness", label: "Codex", installed: false, signedIn: false, models: [], agents: [], setup, ...fields });
const ready = codex({ installed: true, signedIn: true, setup: undefined, models: [{ id: "gpt-5.4", label: "GPT-5.4", default: true, efforts: [] }] });

const Part = (name) => `export const ${name} = ({ children }) => h("div", null, children);`;
installLoader({
  stubs: { "@/lib/i18n": STUBS.i18n },
  replace: {
    "/lib/models/harness-listing.ts": `
      export { harnessQueryKey } from "./harnesses.ts";
      const state = globalThis.__onMachine;
      export async function listHarnesses(...args) { state.listed.push(args); if (state.refused) throw state.refused; return state.rows; }
      export async function checkHarness(...args) { state.checked.push(args); return state.found; }
    `,
    "/lib/session-store/session-ui-snapshot.ts": "export const readCachedLocalHarnesses = () => undefined; export const writeCachedLocalHarnesses = () => { throw new Error('the listing of another machine was kept as this computer\\u0027s'); };",
    "/components/chat/top-bar/bound-chat.tsx": "export const useBoundChat = () => ({ sessionId: null, chatKey: 'local_1' });",
    "/components/chat/composer/state/use-session-agent-settings.ts": "export const useSessionAgentSettings = () => ({ chat: { harness: globalThis.__onMachine.harness } });",
    "/lib/session-store/index.ts": "export const useSessionStore = (select) => select({ conversations: {}, pendingProjectsByChat: { local_1: 'p2' } });",
    "/lib/projects/list-projects.ts": `
      const listing = { current_project_id: null, projects: [{ id: "p1", is_default: true }, { id: "p2", machine_id: "box" }] };
      export const peekSessionProjects = () => listing;
      export const subscribeSessionProjects = () => () => {};
    `,
    "/lib/machines/store.ts": `
      const items = [{ id: "box", name: "The box", method: "wsl" }];
      export const useMachines = (select) => select({ items: globalThis.__onMachine.removed ? [] : items, loaded: true });
      export const findMachine = (all, id) => all.find((one) => one.id === id);
      export const machineKeepsFiles = (one) => one?.method === "wsl" || one?.method === "ssh";
      export const projectMachineId = (project) => project.machine_id || null;
    `,
    "/lib/format-utils/toast.ts": "export const showToast = (said) => { globalThis.__onMachine.toasts.push(said); };",
    "/lib/agents/session-harness.ts": `
      export const ensureChatSession = async () => "s1";
      export const switchSessionHarness = async (...args) => { globalThis.__onMachine.switched.push(args); return { data: {} }; };
      export const chooseHarnessAgent = async () => {};
    `,
    "/lib/desktop/desktop-bridge.ts": "export const desktopBridge = () => null;",
    "/lib/tabs/center-tabs-store.ts": "export const useCenterTabs = () => null;",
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
const { useHarness, useHarnessPick } = await import("../../../components/chat/top-bar/menus/harness-menu.tsx");
const { HarnessSignInNotice } = await import("../../../components/chat/composer/harness-sign-in/harness-sign-in.tsx");
const { closeHarnessSetup } = await import("../../../components/chat/composer/harness-sign-in/harness-setup-store.ts");
const { machineNote } = await import("../../../components/chat/top-bar/menus/harness-menu.tsx");
const { harnessNeeds, canSetUp, MachineListingError } = await import("../../../lib/models/harnesses.ts");

const settle = (run = () => {}) => act(async () => { run(); await new Promise((resolve) => setTimeout(resolve, 20)); });
let menu;
function Menu() {
  const harness = useHarness(true);
  menu = { harness, pick: useHarnessPick(harness, () => {}) };
  return null;
}
async function open() {
  const client = new QueryClient({ defaultOptions: { queries: { gcTime: 0, retry: false } } });
  const view = await render(h(QueryClientProvider, { client }, h(Menu), h(HarnessSignInNotice)));
  await settle();
  return view;
}
const click = async (view, label) => {
  await settle(() => [...view.container.querySelectorAll("button")].find((one) => one.textContent === label).click());
};

beforeEach(() => {
  closeHarnessSetup();
  Object.assign(state, { listed: [], checked: [], rows: [codex()], found: undefined, switched: [], harness: "codex", toasts: [], refused: null, removed: false });
});

test("a draft lists the harnesses of its project's machine", async () => {
  const view = await open();
  assert.deepEqual(state.listed[0], [null, "p2"]);
  assert.equal(menu.harness.machine.name, "The box");
  assert.equal(menu.harness.entry.setup.connect, "wsl -d Ubuntu");
  await view.unmount();
});

test("the notice names the machine, and its commands are shown", async () => {
  const view = await open();
  assert.match(view.container.textContent, /Codex is not installed on The box\./);
  await click(view, "Show Commands");
  const copies = [...view.container.querySelectorAll("[data-copies]")].map((one) => one.getAttribute("data-copies"));
  assert.deepEqual(copies, ["wsl -d Ubuntu", "npm install -g @openai/codex", "codex login"]);

  // Still missing: the dialog stays. Installed and signed in since: it is chosen, or already was.
  state.found = codex();
  await click(view, "Check Again");
  assert.deepEqual(state.checked[0], [null, "codex", "p2"]);
  assert.ok(view.container.querySelector("[role=dialog]"));
  state.found = ready;
  state.rows = [ready];
  await click(view, "Check Again");
  assert.match(state.toasts.at(-1), /Codex is ready on The box/);
  assert.equal(view.container.querySelector("[role=dialog]"), null);
  await view.unmount();
});

test("picking a missing harness opens its commands and does not switch", async () => {
  state.harness = null;
  const view = await open();
  await settle(() => void menu.pick("codex", codex()));
  assert.ok(view.container.querySelector("[role=dialog]"));
  assert.equal(state.switched.length, 0);
  await view.unmount();
});

test("a machine that was removed or switched off is named in the menu and above the composer", async () => {
  state.removed = true;
  state.refused = new MachineListingError("project app is on machine 'box', which no longer exists.", "removed", "box");
  const view = await open();
  assert.deepEqual(state.listed[0], [null, "p2"], "asked for the project, not for this computer");
  assert.match(machineNote(menu.harness, (en) => en), /on the machine box, which was removed/);
  assert.match(machineNote(menu.harness, (_en, zh) => zh), /机器 box 上，但该机器已被移除/);
  assert.match(view.container.querySelector("[data-harness-needs=machine]").textContent, /which was removed/);
  await view.unmount();
  state.removed = false;
  state.refused = new MachineListingError("said in English", "", "");
  assert.equal(machineNote({ error: state.refused, machine: null, reading: false }, (en) => en), "said in English");
});

test("what a harness needs there", () => {
  assert.equal(harnessNeeds(codex()), "setup");
  assert.equal(harnessNeeds(ready), null);
  assert.equal(harnessNeeds(codex({ setup: undefined, error: "this_computer_only" })), "this_computer_only");
  assert.equal(harnessNeeds(codex({ setup: undefined, error: "unreachable" })), "unreachable");
  assert.ok(canSetUp(codex()) && !canSetUp(ready));
  assert.ok(!canSetUp(codex({ setup: undefined })));
});
