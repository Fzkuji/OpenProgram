// The phone's Pull requests page while the folder's Git gives no answer: it says so, asks again
// on request and once the connection is back, and keeps what was read before.
import assert from "node:assert/strict";
import { test } from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

const nothing = (names) => names.map((name) => `export const ${name} = () => null;`).join("\n");
installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "framework7-react": `import { createElement as h } from "react";
      const box = ({ children }) => h("div", null, children);
      export { box as Block, box as BlockTitle, box as Button, box as List, box as ListButton, box as ListItem, box as Page, box as Segmented };
      export const Navbar = ({ title }) => h("h1", null, title);`,
    "@/components/app-core": `import { createElement as h } from "react";
      export const PENDING_PANE = h("div", { "data-pending": "" }); export const ReviewTabPane = () => null;`,
    "@/components/shell-part": "export const shellPart = () => ({ branch }) => `pull requests of ${branch}`;",
    "@/components/chat/pane/session-actions-menu": "export const useSessionActions = () => ({ conv: null, actions: {}, title: '' });",
    "@/components/chat/top-bar/chips/model-mark": nothing(["AgentMark"]),
    "@/components/solar-icons": nothing(["SolarIcon"]),
    "@/components/sidebar/sessions/helpers": nothing(["displayTitle"]),
    "@/lib/chat/add-to-draft": nothing(["addToDraft"]),
    "@/lib/chat/session-auto-rename": nothing(["autoRenameSession"]),
    "@/lib/chat/copy-conversation": nothing(["copyConversation"]),
    "@/lib/files/files-shared": "export const useCurrentProject = () => ({ id: 'p', path: '/srv/app' });",
    "@/lib/session-store": nothing(["useSessionStore"]),
    "@/lib/machines/store": `export const useMachines = (read) => read({ items: [] });
      export const findMachine = () => null, machineKeepsFiles = () => true, projectFilesReadable = () => true;
      export const projectFolderHere = () => false, projectMachineId = () => "nas";`,
    "@/lib/models/harnesses": nothing(["agentName"]),
    "@/lib/net/ws/ws-request": "export const wsRequest = (action, payload) => { globalThis.asked.push([action, payload]); return globalThis.answer(); };",
    "@/lib/prefs/transcript-view": nothing(["setSessionTranscriptView"]),
    "./phone-dialogs": nothing(["askDelete", "askRename"]),
    "./phone-nav": nothing(["openDetails", "openSessionWhenReady"]),
    "./phone-router": nothing(["backTo"]),
  },
});
installDom({ pathname: "/s/c" });
const { createElement: h } = await import("react");
const { PhoneDetails } = await import("../../components/phone/phone-details.tsx");
const { dispatchOpened } = await import("../../lib/net/ws/change-bus.ts");
const settle = () => new Promise((resolve) => setTimeout(resolve, 0));
const repository = { path: "/srv/app", status: { is_repo: true, root: "/srv/app", branch: "main" } };

test("a Git that does not answer is named, and asked again", async () => {
  globalThis.asked = [];
  globalThis.answer = async () => null;
  const view = await render(h(PhoneDetails, { sessionId: "c", page: "pulls" }));
  await view.act(settle);
  const alert = () => view.container.querySelector('[role="alert"]')?.textContent ?? "";
  const again = () => view.act(async () => {
    [...view.container.querySelectorAll("button")].find((one) => one.textContent === "Try again").click();
    await settle();
  });
  assert.match(alert(), /did not answer\. The machine may be off/);
  assert.equal(view.container.querySelector("[data-pending]"), null);

  // A machine that cannot be reached is answered as a Git that did not finish.
  globalThis.answer = async () => ({ path: "/srv/app", status: { is_repo: true, error: "git did not answer in time" } });
  await again();
  assert.match(alert(), /did not answer/);
  assert.deepEqual(globalThis.asked, Array(2).fill(["git_folder_status", { path: "/srv/app", include_branches: true, machine_id: "nas" }]));

  globalThis.answer = async () => repository;
  await again();
  assert.match(view.container.textContent, /pull requests of main/);

  globalThis.answer = async () => null;
  await view.act(async () => { window.dispatchEvent(new Event("op:git-changed")); await settle(); });
  assert.match(view.container.textContent, /pull requests of main/, "what was read before stays");
  await view.unmount();
});

test("on GitLab the page is called by GitLab's word", async () => {
  globalThis.asked = [];
  globalThis.answer = async () => ({ ...repository, status: { ...repository.status, host: { kind: "gitlab", name: "GitLab", host: "gitlab.com", url: "" } } });
  const view = await render(h(PhoneDetails, { sessionId: "c", page: "pulls" }));
  await view.act(settle);
  assert.equal(view.container.querySelector("h1").textContent, "Merge requests");
  await view.unmount();
});

test("the page fills once the connection is back", async () => {
  globalThis.asked = [];
  globalThis.answer = async () => null;
  const view = await render(h(PhoneDetails, { sessionId: "c", page: "pulls" }));
  await view.act(settle);
  globalThis.answer = async () => repository;
  await view.act(async () => { dispatchOpened(); await settle(); });
  assert.match(view.container.textContent, /pull requests of main/);
  await view.unmount();
  dispatchOpened();
  assert.equal(globalThis.asked.length, 2, "nothing is asked for a page that is gone");
});
