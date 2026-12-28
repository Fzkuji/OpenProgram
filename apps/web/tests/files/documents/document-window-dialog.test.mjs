// Regression coverage for BROW-02 (no window.prompt in DocumentWindow; controlled
// radix-nova Dialog + Input with Cancel elevated left, Confirm default right),
// BROW-04 (OfficeSurface hides empty host when fallback preview is active),
// and BROW-11 (no native <select> in DocumentWindow).
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { installLoader } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";
import { fakeDatabase } from "./_fake-indexeddb.mjs";

const dialogStub = `
import { createElement as h } from "react";
export const Dialog = ({ open, children }) => (open ? h("div", { "data-dialog-open": "true" }, children) : null);
export const DialogContent = ({ children, ...rest }) => h("div", { role: "dialog", "aria-modal": "true", ...rest }, children);
export const DialogHeader = ({ children }) => h("div", null, children);
export const DialogTitle = ({ children }) => h("h2", null, children);
export const DialogDescription = ({ children }) => h("p", null, children);
export const DialogFooter = ({ children }) => h("div", { "data-dialog-footer": "true" }, children);
`;

installLoader({
  stubs: {
    "@/components/ui/dialog": dialogStub,
    "@/components/ui/dropdown-menu": `
      import { createElement as h } from "react";
      const pass = ({ children }) => h("div", null, children);
      export const DropdownMenu = pass;
      export const DropdownMenuTrigger = ({ children }) => children;
      export const DropdownMenuContent = ({ children }) => h("div", { role: "menu" }, children);
      export const DropdownMenuItem = ({ children, onSelect, disabled }) =>
        h("button", { type: "button", role: "menuitem", disabled, onClick: () => !disabled && onSelect?.({ preventDefault() {} }) }, children);
      export const DropdownMenuSeparator = () => h("hr");
    `,
    "@/components/ui/select": `
      import { createElement as h } from "react";
      export const SimpleSelect = ({ value, onValueChange, options, "aria-label": label }) =>
        h("div", { "data-simple-select": label, "data-value": value }, options.map((o) => h("button", { key: o.value, type: "button", onClick: () => onValueChange(o.value) }, o.label)));
    `,
    "@/components/animated-icons": "export const FileTextIcon = () => null; export const RefreshCwIcon = () => null; export const SearchIcon = () => null; export const QuoteIcon = () => null; export const XIcon = () => null;",
    "@/components/chat/messages/bubbles/use-action-icon-animation": "export const useActionIconAnimation = () => ({});",
    "@/lib/documents/office-editor": "export const convertOfficeDocument = async (...args) => { (globalThis.__officeConvertCalls ??= []).push(args); return { path: args[2] }; };",
    "@/lib/documents/raster-format": "export const convertRasterToPng = async (...args) => { (globalThis.__pngConvertCalls ??= []).push(args); return { path: args[2] }; };",
  },
  replace: {
    "/lib/files/open-html-page.ts": "export const openHtmlPage = () => {}; export const projectFileAbsolutePath = async (id, path) => `/work/${id}/${path}`;",
    "/components/files/surfaces/office-surface.tsx": "export const OfficeSurface = () => null;",
    "/components/files/surfaces/pdf-surface.tsx": "export const PdfSurface = () => null;",
    "/components/files/surfaces/raster-surface.tsx": "export const RasterSurface = () => null;",
    "/components/files/surfaces/svg-surface.tsx": "export const SvgSurface = () => null;",
  },
});

installDom();
const { createElement: h } = await import("react");
const { DocumentWindow } = await import("../../../components/files/surfaces/document-window.tsx");
const { documentControllers } = await import("../../../lib/files/document/document-controller-registry.ts");
const { documentNotice } = await import("../../../lib/files/document/document-notice.ts");
const toasts = [];
window.addEventListener("op:toast", (event) => toasts.push(event.detail.message));
const { DocumentController } = await import("../../../lib/files/document/document-controller.ts");
const { documentIdentityKey } = await import("../../../lib/files/document/document-types.ts");

function makeController(path, bytes = new Blob(["fake-jpg"], { type: "image/jpeg" })) {
  const state = {
    identity: { kind: "project", projectId: "p1", path },
    status: "idle",
    snapshot: { bytes, mtime: 1, revision: "r1" },
    draft: null,
    generation: 1,
    editorRevision: 1,
    error: null,
    restoring: false,
    renaming: false,
    externalChanged: false,
  };
  return {
    identity: state.identity,
    isClosing: () => false,
    hasLocalChanges: () => false,
    getState: () => state,
    subscribe: () => () => {},
    load: async () => {},
    follow: async () => null,
    checkForUpdates: async () => {},
    flush: async () => {},
    reload: async () => {},
    listVersions: async () => [],
    readDisk: async () => ({ bytes }),
    discardDraft: async () => {},
    restore: async () => {},
  };
}

test("BROW-02 & BROW-11: DocumentWindow source has zero window.prompt calls, zero native <select> elements, and every openPrompt provides description", () => {
  const src = readFileSync(new URL("../../../components/files/surfaces/document-window.tsx", import.meta.url), "utf8");
  assert.doesNotMatch(src, /\bwindow\.prompt\b/, "DocumentWindow must never call window.prompt()");
  assert.doesNotMatch(src, /<select\b/, "DocumentWindow must use shared SimpleSelect instead of native <select>");
  assert.match(src, /MotionDrawer/, "DocumentWindow history aside must use MotionDrawer");
  const openCalls = src.match(/openPrompt\(\{[\s\S]*?\}\)/g) ?? [];
  assert.equal(openCalls.length, 4, "the converted file, the PNG copy, the copy of a draft and the text on an image use openPrompt");
  for (const call of openCalls) {
    assert.match(call, /\bdescription:/, `every openPrompt call must supply a DialogDescription: ${call}`);
  }
  assert.match(src, /aria-describedby=\{promptError \? promptErrorId : undefined\}/, "prompt Input links validation alert via aria-describedby");
});

test("BROW-02: PNG conversion opens controlled radix-nova Dialog (Cancel elevated left, Confirm default right) without calling window.prompt", async () => {
  let nativePromptCalled = false;
  globalThis.window.prompt = () => {
    nativePromptCalled = true;
    return "should-not-run.png";
  };
  globalThis.__pngConvertCalls = [];
  const key = documentIdentityKey({ kind: "project", projectId: "p1", path: "images/photo.jpg" });
  documentControllers.set(key, makeController("images/photo.jpg"));

  const view = await render(h(DocumentWindow, { projectId: "p1", path: "images/photo.jpg" }));
  const { container } = view;

  const convertBtn = [...container.querySelectorAll("button")].find((b) =>
    b.getAttribute("aria-label") === "Convert to PNG" || b.textContent?.includes("Convert to PNG")
  );
  assert.ok(convertBtn, "Convert to PNG trigger is rendered for non-PNG raster image");

  await view.act(async () => { convertBtn.click(); });
  assert.equal(nativePromptCalled, false, "native window.prompt must not be invoked");

  const dialog = container.querySelector('[role="dialog"]');
  assert.ok(dialog, "controlled Dialog opens for PNG target path");
  assert.ok(dialog.querySelector("p")?.textContent?.length > 0, "Dialog renders DialogDescription");
  const input = dialog.querySelector("input");
  assert.ok(input, "Dialog renders an Input field");
  assert.equal(input.value, "images/photo.png");

  // Submitting an invalid path shows a role="alert" linked to the input via aria-describedby.
  input.type ||= "text";
  await view.act(async () => {
    Object.getOwnPropertyDescriptor(Object.getPrototypeOf(input), "value").set.call(input, "images/photo.jpg");
    input.dispatchEvent(new window.Event("input", { bubbles: true }));
  });
  await view.act(async () => {
    dialog.querySelector("form").dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true }));
  });
  const alertEl = dialog.querySelector('[role="alert"]');
  assert.ok(alertEl, "invalid path displays inline role=alert error");
  assert.equal(input.getAttribute("aria-describedby"), alertEl.getAttribute("id"), "Input aria-describedby links to validation error id");

  const footerButtons = [...dialog.querySelectorAll('[data-dialog-footer="true"] button')];
  assert.equal(footerButtons.length, 2, "Dialog footer has Cancel and Confirm buttons");
  assert.equal(footerButtons[0].textContent, "Cancel");
  assert.equal(footerButtons[0].getAttribute("data-variant"), "elevated", "Cancel button uses elevated variant on the left");
  assert.equal(footerButtons[1].textContent, "Convert");
  assert.equal(footerButtons[1].getAttribute("data-variant"), "default", "Confirm button uses default variant on the right");

  await view.act(async () => { footerButtons[0].click(); });
  assert.equal(container.querySelector('[role="dialog"]'), null, "Cancel closes the Dialog cleanly");
  assert.equal(globalThis.__pngConvertCalls.length, 0, "Cancelling does not invoke conversion");

  await view.unmount();
  documentControllers.delete(key);
  delete globalThis.__pngConvertCalls;
});

test("an image opened as a file is named to the chat after its edits are saved", async () => {
  const { useSessionStore } = await import("../../../lib/session-store/index.ts");
  useSessionStore.setState({ currentSessionId: "s1", activeChatKey: "s1", composerDrafts: { s1: "Typed before." } });
  const key = documentIdentityKey({ kind: "project", projectId: "p1", path: "img/a.png" });
  const controller = makeController("img/a.png");
  const saves = [];
  controller.hasLocalChanges = () => true;
  controller.flush = async () => { saves.push("saved"); };
  documentControllers.set(key, controller);
  const view = await render(h(DocumentWindow, { projectId: "p1", path: "img/a.png" }));
  const button = () => [...view.container.querySelectorAll("button")].find((each) => each.getAttribute("aria-label") === "Edit by description");
  assert.ok(button(), "the preview of an open image has the button");
  const press = () => view.act(async () => { button().click(); await new Promise((resolve) => setTimeout(resolve, 50)); });
  const draft = () => useSessionStore.getState().composerDrafts.s1;
  await press();
  assert.deepEqual(saves, ["saved"]);
  assert.match(draft(), /^Typed before\.\n\nEdit the image "\/work\/p1\/img\/a\.png"\. Change:/);

  const before = draft();
  toasts.length = 0;
  controller.flush = async () => { throw new Error("The file cannot be saved"); };
  await press();
  assert.equal(draft(), before, "the tool would read the picture without the edits");
  assert.deepEqual(toasts.splice(0), ["The file cannot be saved"]);
  await view.unmount();
  documentControllers.delete(key);
});

test("a text of 6 MB is saved, and a draft of a file that another program changed can be saved as a copy", async () => {
  const { createHash } = await import("node:crypto");
  const { useCenterTabs } = await import("../../../lib/tabs/center-tabs-store.ts");
  const database = globalThis.indexedDB = fakeDatabase();
  const files = new Map([["notes/a.txt", "old"]]);
  const revision = (path) => files.has(path) ? createHash("sha256").update(files.get(path)).digest("hex") : "absent";
  const fetchImpl = async (url, init) => {
    const path = new URLSearchParams(url.split("?")[1]).get("path");
    if (url.includes("/stat?")) return Response.json({ version: revision(path) });
    if (init.method !== "PUT") return new Response(files.get(path), { headers: {
      "x-document-revision": revision(path), "x-document-version": revision(path), "x-document-encoding": "utf-8" } });
    if (init.headers["x-baseline-revision"] !== revision(path)) return Response.json({ error: "CONFLICT" }, { status: 409 });
    files.set(path, await init.body.text());
    return Response.json({ ok: true, status: "committed", revision: revision(path) });
  };
  const controller = new DocumentController({ projectId: "p1", path: "notes/a.txt", fetchImpl, debounceMs: 60000, maxDebounceMs: 60000 });
  const leave = controller.subscribe(() => {});
  await controller.load();
  const large = "0123456789abcde\n".repeat(6 * 65536);
  controller.update(large);
  await controller.flush();
  assert.ok(files.get("notes/a.txt") === large);
  assert.equal(database.stores.document_drafts.size, 0);

  controller.update("mine");
  files.set("notes/a.txt", "theirs");
  await assert.rejects(controller.flush(), /Another program changed this file/);
  const view = await render(h(DocumentWindow, { projectId: "p1", path: "notes/a.txt" }));
  const button = (label) => [...view.container.querySelectorAll("button")].find((each) => each.textContent === label);
  assert.equal(button("Retry"), undefined, "the file has another content, so the same save fails again");
  const saveCopy = async () => {
    await view.act(async () => { button("Save a copy").click(); });
    const dialog = view.container.querySelector('[role="dialog"]');
    assert.equal(dialog.querySelector("input").value, "notes/a 2.txt");
    await view.act(async () => {
      dialog.querySelector("form").dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true }));
      await new Promise((resolve) => setTimeout(resolve, 100));
    });
  };
  files.set("notes/a 2.txt", "taken");
  toasts.length = 0;
  await saveCopy();
  assert.deepEqual([toasts.length, files.get("notes/a 2.txt")], [1, "taken"]);
  assert.match(toasts[0], /destination already exists/);
  const notices = [...view.container.querySelectorAll("[data-document-notice]")];
  assert.deepEqual(notices.map((notice) => [...notice.querySelectorAll("button")].map((each) => each.textContent)),
    [["Save a copy", "View disk version", "Export draft", "Discard draft"]]);
  files.delete("notes/a 2.txt");
  await saveCopy();
  assert.deepEqual([...files], [["notes/a.txt", "theirs"], ["notes/a 2.txt", "mine"]]);
  assert.ok(useCenterTabs.getState().tabs.some((tab) => tab.path === "notes/a 2.txt"));
  assert.equal(controller.hasLocalChanges(), false);
  assert.equal(await controller.getState().snapshot.bytes.text(), "theirs");
  await view.unmount();
  leave();
  delete globalThis.indexedDB;
});

test("for every state of a file the window has at most one notice, and a changed file comes first", async () => {
  const path = "notes/states.txt";
  const controller = makeController(path, new Blob(["text"], { type: "text/plain" }));
  let show;
  controller.subscribe = (listener) => { show = listener; return () => {}; };
  const key = documentIdentityKey(controller.identity);
  documentControllers.set(key, controller);
  const view = await render(h(DocumentWindow, { projectId: "p1", path }));
  const failure = (more) => Object.assign(new Error("reason"), more);
  const idle = { reading: false, changed: false };
  for (const externalChanged of [false, true]) for (const draft of [null, new Blob(["mine"], { type: "text/plain" })])
    for (const error of [null, failure({ status: 409, code: "CONFLICT" }), failure({ status: 422, code: "NOT_IN_ENCODING" }), failure({ status: 503 }), new TypeError("offline")])
      for (const encoding of ["utf-8", "unknown", null]) {
        const { snapshot } = controller.getState();
        const state = { ...controller.getState(), externalChanged, draft, error, status: error ? "error" : draft ? "dirty" : "idle",
          snapshot: encoding && { ...snapshot, encoding } };
        const expected = externalChanged ? "changed" : error?.status === 422 ? "encoding" : error && (encoding || error.status === 409) ? "failed" : encoding === "unknown" ? "unknown-encoding" : null;
        await view.act(async () => { show(state); });
        const drawn = [...view.container.querySelectorAll("[data-document-notice]")];
        assert.deepEqual(drawn.map((each) => each.getAttribute("data-document-notice")), expected ? [expected] : []);
        assert.equal(documentNotice(state, idle)?.kind ?? null, expected);
        if (expected === "changed") assert.equal(drawn[0].querySelector("button").textContent, draft ? "Save a copy" : "Refresh");
        assert.equal(documentNotice(state, { reading: true, changed: false })?.kind ?? null, externalChanged ? null : expected, "the window reads the change itself");
        assert.equal(documentNotice(state, { reading: false, changed: true }).kind, expected ?? "read-change");
      }
  await view.unmount();
  documentControllers.delete(key);
});

test("BROW-04: OfficeSurface hides its editor host while the content is shown in its place", () => {
  const src = readFileSync(new URL("../../../components/files/surfaces/office-surface.tsx", import.meta.url), "utf8");
  assert.match(src, /hidden=\{withContent\}/, "Office host div must be hidden when the content stands in for the editor");
  assert.match(src, /display:\s*withContent\s*\?\s*"none"/, "Office host sets display:none when the content stands in for the editor");
});

test("a late oversized read cannot offer its download for another project file", async () => {
  const draftStore = { get: async () => null };
  let finish;
  const response = new Promise(resolve => { finish = resolve; });
  const source = new DocumentController({ projectId: "p1", path: "large & old.docx", draftStore, fetchImpl: async () => (await response).clone() });
  const denied = new DocumentController({ projectId: "p1", path: "other.docx", draftStore,
    fetchImpl: async () => new Response(null, { status: 403 }) });
  const windowFor = (file) => h(DocumentWindow, { projectId: "p1", path: file.identity.path });
  const view = await render(windowFor(source));
  const link = () => view.container.querySelector('a[download]');
  try {
    await view.rerender(windowFor(denied));
    await view.act(async () => {
      finish(Response.json({ error: "PAYLOAD_TOO_LARGE" }, { status: 413 }));
      await assert.rejects(source.load(), { status: 413 });
    });
    assert.equal(link(), null);
    await view.rerender(windowFor(source));
    assert.equal(link().getAttribute("href"), "/files/raw?project_id=p1&path=large%20%26%20old.docx");
    assert.equal(link().getAttribute("download"), source.identity.path);
    await view.rerender(windowFor(denied));
    assert.equal(link(), null);
  } finally {
    await view.unmount();
    for (const file of [source, denied]) documentControllers.delete(documentIdentityKey(file.identity));
  }
});
