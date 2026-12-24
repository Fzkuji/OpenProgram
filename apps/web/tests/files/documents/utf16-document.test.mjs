/** Text with a UTF-16 byte order mark (what Windows PowerShell 5.1 writes when
 *  its output is redirected) reads as text in the document window, and has no
 *  editor there: saving writes UTF-8. */
import assert from "node:assert/strict";
import test from "node:test";
import { installLoader, STUBS } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

const nothing = (name) => `export const ${name} = () => null;`;
installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/components/animated-icons": "export const FileTextIcon = () => null; export const RefreshCwIcon = () => null; export const SearchIcon = () => null; export const XIcon = () => null;",
    "@/components/chat/messages/bubbles/use-action-icon-animation": "export const useActionIconAnimation = () => ({});",
    "@/components/ui/confirm-dialog": "export const confirmAction = async () => false;",
    "@/lib/net/ws/changes": "export const useChanged = () => {}; export const onReconnected = () => () => {};",
    "@/lib/documents/office-editor": nothing("convertOfficeDocument"),
    "@/lib/documents/raster-format": nothing("convertRasterToPng"),
    "@/lib/documents/raster-editor": "export const DEFAULT_RASTER_COLOR = '#000';",
    "@/lib/tabs/center-tabs-store": "export const useCenterTabs = { getState: () => ({ tabs: [] }) };",
    "../file-viewer": [
      "import { createElement as h } from 'react';",
      "export const EditorArea = ({ value }) => h('textarea', { 'data-editor': value });",
      "export const NumberedCode = ({ content, line }) => h('code', { 'data-at-line': String(line) }, content);",
      "export const FileViewer = ({ snapshot, onDraftChange }) => h('pre', { 'data-binary': String(snapshot.binary), 'data-writes': String(Boolean(onDraftChange)) }, snapshot.content);",
    ].join("\n"),
    "./office-surface": nothing("OfficeSurface"),
    "./pdf-surface": nothing("PdfSurface"),
    "./raster-surface": nothing("RasterSurface"),
  },
});
installDom();

const { createElement } = await import("react");
const { DocumentWindow } = await import("../../../components/files/surfaces/document-window.tsx");
const { DocumentController } = await import("../../../lib/files/document/document-controller.ts");
const { MemoryDraftStore } = await import("../../../lib/files/drafts/file-draft-store.ts");
const { setDraftStoreAdapterForTests } = await import("../../../lib/files/drafts/file-drafts.ts");
setDraftStoreAdapterForTests(new MemoryDraftStore());

const TEXT = "name: \u4f60\u597d\r\n";
function utf16(text, bigEndian = false) {
  const bytes = new Uint8Array(2 + text.length * 2);
  const view = new DataView(bytes.buffer);
  view.setUint16(0, 0xfeff, !bigEndian);
  for (let i = 0; i < text.length; i++) view.setUint16(2 + i * 2, text.charCodeAt(i), !bigEndian);
  return bytes;
}
class Records { async get() { return null; } async put() { return 1; } async delete() {} }
const revision = "a".repeat(64);
function open(path, disk, extra = {}) {
  return new DocumentController({
    projectId: "p", path, draftStore: new Records(), ...extra,
    fetchImpl: async (url) => String(url).includes("/stat?") ? Response.json({ version: "v" })
      : new Response(disk.bytes, { headers: { "x-document-revision": revision, "x-document-version": "v" } }),
  });
}
const settle = (view) => view.act(async () => { for (let i = 0; i < 5; i++) await new Promise((resolve) => setTimeout(resolve, 0)); });
const buttons = (view) => [...view.container.querySelectorAll("button")].map((button) => button.getAttribute("aria-label"));

test("the bytes after a UTF-16 mark decide between text and binary", async () => {
  const cases = [
    [utf16(TEXT), false, "utf-16le"], [utf16(TEXT, true), false, "utf-16be"],
    [new TextEncoder().encode(TEXT), false, undefined],
    [new Uint8Array([0xff, 0xfe, 0x00, 0x00, 0x41, 0x00]), true, undefined], // a NUL, as in UTF-32
    [new Uint8Array([0xff, 0xfe, 0x00, 0xd8, 0x41, 0x00]), true, undefined], // half a surrogate pair
    [new Uint8Array([0xff, 0xfe, 0x41]), true, undefined], // half a code unit
  ];
  for (const [index, [bytes, binary, encoding]] of cases.entries()) {
    for (const readOnly of [false, true]) {
      const snapshot = await open(`case-${index}-${readOnly}.txt`, { bytes }, { readOnly }).readDisk();
      assert.deepEqual([snapshot.binary, snapshot.encoding], [binary, encoding], `case ${index}`);
    }
  }
});

// A known text extension, and one the window recognises by the bytes alone.
for (const path of ["out.txt", "settings.unknownext"]) {
  test(`${path} in UTF-16 is shown and has no editor`, async () => {
    open(path, { bytes: utf16(TEXT) });
    const view = await render(createElement(DocumentWindow, { projectId: "p", path }));
    await settle(view);
    const shown = view.container.querySelector("pre");
    assert.equal(shown.textContent, TEXT);
    assert.equal(shown.getAttribute("data-binary"), "false");
    assert.equal(shown.getAttribute("data-writes"), "false");
    assert.ok(!buttons(view).includes("Edit"));
    assert.match(view.container.textContent, /UTF-16, read-only/);
    await view.unmount();
  });
}

test("an open editor closes when the file is read again as UTF-16, and returns with UTF-8", async () => {
  const disk = { bytes: new TextEncoder().encode("before") };
  const controller = open("log.txt", disk);
  const view = await render(createElement(DocumentWindow, { projectId: "p", path: "log.txt" }));
  await settle(view);
  const edit = [...view.container.querySelectorAll("button")].find((button) => button.getAttribute("aria-label") === "Edit");
  await view.act(async () => { edit.click(); });
  assert.ok(view.container.querySelector("textarea"));
  disk.bytes = utf16(TEXT);
  await view.act(() => controller.refresh());
  await settle(view);
  assert.ok(!view.container.querySelector("textarea"));
  const shown = view.container.querySelector("pre");
  assert.equal(shown.textContent, TEXT);
  assert.equal(shown.parentElement.hidden, false);
  disk.bytes = new TextEncoder().encode("after");
  await view.act(() => controller.refresh());
  await settle(view);
  assert.ok(buttons(view).includes("Edit"));
  await view.unmount();
});

test("a restored UTF-16 version is still known as UTF-16", async () => {
  const controller = new DocumentController({
    projectId: "p", path: "restored.txt", draftStore: new Records(),
    fetchImpl: async (url) => String(url).includes("/history/content") ? new Response(utf16(TEXT))
      : Response.json({ ok: true, status: "committed", revision: "b".repeat(64) }),
  });
  await controller.hydrate({ bytes: "now", revision });
  await controller.restore("v1");
  assert.equal(controller.getState().snapshot.encoding, "utf-16le");
  await controller.close();
});

test("a file opened at a line shows its source there until another view is chosen", async () => {
  open("notes.md", { bytes: new TextEncoder().encode("# A\n\nfound") });
  const at = (line, lineSequence) => createElement(DocumentWindow, { projectId: "p", path: "notes.md", line, lineSequence });
  const view = await render(at(3, 1));
  await settle(view);
  const shown = () => view.container.querySelector("code")?.getAttribute("data-at-line") ?? null;
  assert.equal(shown(), "3");
  assert.equal(view.container.querySelector("code").textContent, "# A\n\nfound");
  const press = (label) => view.act(() => view.container.querySelector(`[aria-label="${label}"]`).dispatchEvent(new window.Event("click", { bubbles: true })));
  await press("Preview");
  await settle(view);
  assert.equal(shown(), null);
  assert.ok(view.container.querySelector("pre"), "the rendered file is back");
  // The same line asked for again, as by a second click on one result, also while the file is edited.
  await press("Edit");
  await view.rerender(at(3, 2));
  await settle(view);
  assert.equal(shown(), "3");
  await view.unmount();
});
