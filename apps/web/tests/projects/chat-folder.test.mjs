// What a chat's folder and conversation bring is asked in one request, and what shows it is loaded when there is something to show.
import assert from "node:assert/strict";
import test from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom } from "../_support/dom.mjs";

const api = globalThis.api = { loaded: [], place: "p1", shown: {} };
const chip = (name) => `import { createElement as h } from "react"; globalThis.api.loaded.push("${name}"); export const ${name} = () => h("i", null, "${name}");`;
installLoader({
  stubs: { "@/lib/i18n": STUBS.i18n },
  replace: {
    "/components/project-commands/use-chat-folder.ts": "export const useChatFolder = () => ({ target: { session_id: 'chat' }, chat: 'chat', place: globalThis.api.place });",
    "/composer/state/use-session-agent-settings.ts": "export const useSessionAgentSettings = () => ({ chat: { harness: 'opencode' } });",
    "/chips/preview-chip.tsx": chip("PreviewChip"),
    "/chips/commands-chip.tsx": chip("CommandsChip"),
    "/chips/hidden-secrets-chip.tsx": chip("HiddenSecretsChip"),
    "/folder-trust/folder-trust-notice.tsx": chip("FolderTrustNotice"),
  },
});
installDom({ pathname: "/chat" });
const { createElement: h, Fragment } = await import("react");
const { FolderChips } = await import("../../components/chat/composer/environment-row/folder-chips.tsx");
const { FolderNotice } = await import("../../components/folder-trust/folder-notice.tsx");
const { folderFacts, renderFolder, settleFolder } = await import("../_support/chat-folder.mjs");
const { dispatchChanged } = await import("../../lib/net/ws/change-bus.ts");
const wait = (ms) => new Promise((done) => setTimeout(done, ms));
let asked = [];
globalThis.fetch = async (url) => { asked.push(String(url)); return folderFacts(api.shown); };
const composer = () => h(Fragment, null, h(FolderChips), h(FolderNotice));

test("a chat whose folder brings nothing asks once and loads none of the controls", async () => {
  api.shown = { commands: { folder: "/work", commands: [], prepare: null }, trust: { pending: [] }, previews: { previews: [], found: [] }, secrets: { secrets: [] } };
  const view = await renderFolder(composer());
  assert.deepEqual(asked, ["/api/chat-folder?session_id=chat&engine=opencode-harness"]);
  assert.deepEqual([view.container.textContent, api.loaded], ["", []]);

  // What the folder holds now is read once for all of them, and shown.
  asked = [];
  api.shown = { commands: { folder: "/work", commands: [{}], prepare: null }, trust: { pending: [{}] }, previews: { previews: [], found: [{}] }, secrets: { secrets: [{}] } };
  await view.act(async () => {
    for (const topic of ["project_commands", "folder_trust", "web_preview", "hidden_secrets"]) dispatchChanged(topic, null);
    window.dispatchEvent(new window.Event("op:git-changed"));
    await wait(30);
  });
  await settleFolder(view);
  assert.equal(asked.length, 1);
  assert.equal(view.container.textContent, "PreviewChipCommandsChipHiddenSecretsChipFolderTrustNotice");
  await view.unmount();
});

test("the project and the branch of a chat that opens arrive one after the other, and one read serves them", async () => {
  asked = [];
  api.place = "";
  const view = await renderFolder(h(Fragment));
  for (const place of ["p2", "p2 main", "p2 main tree"]) {
    api.place = place;
    await view.rerender(composer());
    await view.act(() => wait(30));
  }
  await settleFolder(view);
  assert.equal(asked.length, 1);
  await view.unmount();
});
