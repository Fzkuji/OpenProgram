/**
 * The file menu every chat file shares: its items, in order, and what
 * each does with the file.
 */
import assert from "node:assert/strict";
import test from "node:test";
import { installLoader, STUBS } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/components/chat/messages/editing/quote-to-chat": "export const appendToComposer = (...args) => { (globalThis.__composer ??= []).push(args); };",
    "@/lib/clipboard": "export const copyText = async (value) => { (globalThis.__copied ??= []).push(value); return true; };",
    "@/lib/format-utils/toast": "export const showToast = () => {};",
    "@/lib/files/local-file-url": "export const canBrowseLocalFiles = () => globalThis.__local;",
    "@/lib/files/reveal-file": "export const canRevealFiles = () => globalThis.__local; export const revealLabel = () => 'Reveal in Finder'; export const openFolderLabel = () => 'Open in Finder'; export const revealAbsolutePath = async (path) => { (globalThis.__revealed ??= []).push(path); return true; };",
  },
});
installDom({ pathname: "/chat" });
globalThis.getComputedStyle = window.getComputedStyle = () => ({ getPropertyValue: () => "", display: "block", animationName: "none" });
window.HTMLElement.prototype.hasPointerCapture ??= () => false;
window.HTMLElement.prototype.releasePointerCapture ??= () => {};
globalThis.DOMRect ??= class { constructor(x = 0, y = 0, width = 0, height = 0) { Object.assign(this, { x, y, width, height, top: y, left: x, right: x + width, bottom: y + height }); } static fromRect(r = {}) { return new DOMRect(r.x, r.y, r.width, r.height); } };

const { createElement } = await import("react");
const { FilePathContextMenu, fileMention } = await import("../../../components/files/file-path-menu.tsx");
const { refreshCodeEditors } = await import("../../../lib/files/code-editors.ts");
const { useMachines } = await import("../../../lib/machines/store.ts");
const { useSessionStore } = await import("../../../lib/session-store/index.ts");

const NO_EDITORS = { editors: [], current: null };

async function openMenu(local, { editors = NO_EDITORS, line, kind = "file", path = "/work/repo/exports/plan.pptx" } = {}) {
  globalThis.__local = local;
  window.openprogramDesktop = local ? {
    openFileInDefaultApp: async (path) => { (globalThis.__defaultOpened ??= []).push(path); return true; },
    editors: {
      list: async () => editors,
      choose: async () => editors,
      open: async (...args) => { (globalThis.__edited ??= []).push(args); return true; },
    },
  } : undefined;
  await refreshCodeEditors();
  const opened = [];
  const view = await render(createElement(FilePathContextMenu, {
    path, kind, line, sessionId: "s1", project: { id: "p1", path: "/work/repo" }, onOpen: () => opened.push(1),
  }, createElement("figure", { id: "card" }, "plan.pptx")));
  await view.act(async () => {
    const event = new window.Event("contextmenu", { bubbles: true, cancelable: true });
    Object.assign(event, { clientX: 10, clientY: 10, button: 2 });
    view.container.querySelector("#card").dispatchEvent(event);
  });
  const labels = () => [...document.querySelectorAll('[data-slot="context-menu-item"], [data-slot="context-menu-sub-trigger"]')].map(item => item.textContent);
  return { view, labels, opened };
}

test("on this machine the menu offers preview, copy, reveal, default app, pin and attach", async () => {
  const { view, labels } = await openMenu(true);
  assert.deepEqual(labels(), ["Open preview", "Copy", "Reveal in Finder", "Open in default app", "Pin to workbench", "Attach as context"]);
  await view.unmount();
});

test("with an editor installed the file opens in it, at the line the chat names", async () => {
  const editors = { editors: [{ id: "vscode", name: "VS Code", folders: true }], current: "vscode" };
  const { view, labels } = await openMenu(true, { editors, line: 12 });
  assert.deepEqual(labels(), ["Open preview", "Copy", "Reveal in Finder", "Open in VS Code", "Open in default app", "Pin to workbench", "Attach as context"]);
  const item = [...document.querySelectorAll('[data-slot="context-menu-item"]')].find(row => row.textContent === "Open in VS Code");
  await view.act(async () => { item.click(); });
  assert.deepEqual(globalThis.__edited.at(-1), ["/work/repo/exports/plan.pptx", { line: 12 }]);
  await view.unmount();
});

test("another installed editor is a submenu away", async () => {
  const editors = { editors: [{ id: "vscode", name: "VS Code", folders: true }, { id: "zed", name: "Zed", folders: true }], current: "zed" };
  const { view, labels } = await openMenu(true, { editors });
  assert.deepEqual(labels().slice(3, 5), ["Open in Zed", "Open in another editor"]);
  await view.unmount();
});

test("from another machine only what works there is offered", async () => {
  const { view, labels } = await openMenu(false);
  assert.deepEqual(labels(), ["Open preview", "Copy", "Pin to workbench", "Attach as context"]);
  await view.unmount();
});

test("a file of a chat on another computer is not opened by a program of this one", async () => {
  const machine = (id, kind, shell) => ({ id, name: id, enabled: true, connection: { kind, label: kind, where: id, known: true }, ...(shell ? { shell } : {}) });
  useMachines.getState().setSnapshot({ kinds: [], items: [machine("studio", "openprogram"), machine("devbox", "ssh", { remote_files: true, instance_scope: "machine" })] });
  const editors = { editors: [{ id: "vscode", name: "VS Code", folders: true }], current: "vscode" };
  const all = ["Open preview", "Copy", "Reveal in Finder", "Open in VS Code", "Open in default app", "Pin to workbench", "Attach as context"];
  // This computer's worker answers for a chat on an SSH host, and links only files that are here.
  for (const [machine_id, offered] of [["studio", ["Open preview", "Copy", "Attach as context"]], ["devbox", all], [undefined, all]]) {
    useSessionStore.setState({ conversations: { s1: { id: "s1", machine_id } } });
    const { view, labels } = await openMenu(true, { editors });
    assert.deepEqual(labels(), offered, machine_id);
    await view.unmount();
  }
});

test("attach adds the file to the message box as a mention", async () => {
  const { view } = await openMenu(true);
  const attach = [...document.querySelectorAll('[data-slot="context-menu-item"]')].find(item => item.textContent === "Attach as context");
  await view.act(async () => { attach.click(); });
  assert.deepEqual(globalThis.__composer.at(-1), ["s1", "@exports/plan.pptx"]);
  assert.equal(fileMention("/a/Q3 deck.pptx"), '@"/a/Q3 deck.pptx"');
  await view.unmount();
});

test("folder menu offers Open in Finder, Copy, Reveal, folder-capable editors and Attach, never default app or pin", async () => {
  const editors = {
    editors: [
      { id: "vscode", name: "VS Code", folders: true },
      { id: "notepad", name: "Notepad", folders: false },
    ],
    current: "notepad",
  };
  const { view, labels, opened } = await openMenu(true, {
    kind: "folder",
    path: "/work/repo/2026-12-30_RAP_Appointment",
    editors,
  });
  assert.deepEqual(labels(), ["Open in Finder", "Copy", "Reveal in Finder", "Open in VS Code", "Attach as context"]);
  const openItem = [...document.querySelectorAll('[data-slot="context-menu-item"]')].find(row => row.textContent === "Open in Finder");
  await view.act(async () => { openItem.click(); });
  assert.deepEqual(opened, [1]);
  await view.unmount();

  const remote = await openMenu(false, { kind: "folder", path: "/work/repo/2026-12-30_RAP_Appointment", editors });
  assert.deepEqual(remote.labels(), ["Copy", "Attach as context"]);
  await remote.view.unmount();
});
