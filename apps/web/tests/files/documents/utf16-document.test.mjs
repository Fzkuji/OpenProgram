/** The Worker says whether a file holds text and gives it in UTF-8. The document
 *  window shows and edits that text, and looks at no byte itself. */
import assert from "node:assert/strict";
import test from "node:test";
import { installLoader, STUBS } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

globalThis.__asked = [];
const nothing = (name) => `export const ${name} = () => null;`;
installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/components/animated-icons": "export const FileTextIcon = () => null; export const RefreshCwIcon = () => null; export const SearchIcon = () => null; export const XIcon = () => null;",
    "@/components/chat/messages/bubbles/use-action-icon-animation": "export const useActionIconAnimation = () => ({});",
    "@/components/ui/confirm-dialog": "export const confirmAction = async (asked) => { globalThis.__asked.push(asked); return globalThis.__answer; };",
    "@/components/ui/select": [
      "import { createElement as h } from 'react';",
      "export const SimpleSelect = ({ value, onValueChange, options, 'aria-label': label }) => h('div', { 'aria-label': label, 'data-value': value },",
      "  options.map((each) => h('button', { key: each.value, onClick: () => onValueChange(each.value) }, each.label)));",
    ].join("\n"),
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
const { isTextBlob } = await import("../../../lib/files/document/document-types.ts");

const TEXT = "name: \u4f60\u597d\r\n";
class Records { async get() { return null; } async put() { return 1; } async delete() {} }
const revision = "a".repeat(64), saved = "b".repeat(64);
/** A controller with a Worker whose file is `disk`. Its raw bytes, given when no text is asked for, are not UTF-8. */
function open(path, disk, extra = {}) {
  const asked = [], puts = [];
  const read = (url, { text, encoding }) => {
    asked.push(url);
    const headers = { "x-document-revision": revision, "x-document-version": "v", "content-type": "application/octet-stream" };
    return encoding && url.includes("text=true") ? new Response(text, { headers: { ...headers, "x-document-encoding": encoding } })
      : new Response(new Uint8Array([0xff, 0xfe, 0xc4, 0xe3]), { headers });
  };
  const controller = new DocumentController({
    projectId: "p", path, draftStore: new Records(), ...extra,
    fetchImpl: async (url, init) => {
      if (String(url).includes("/stat?")) return Response.json({ version: "v" });
      if (init?.method === "PUT") puts.push({ text: await init.body.text(), headers: init.headers });
      if (init?.method) return Response.json({ ok: true, status: "committed", revision: saved });
      return read(String(url), String(url).includes("/history/content") ? disk.earlier : disk);
    },
  });
  return { controller, asked, puts };
}
const settle = (view) => view.act(async () => { for (let i = 0; i < 5; i++) await new Promise((resolve) => setTimeout(resolve, 0)); });
const buttons = (view) => [...view.container.querySelectorAll("button")].map((button) => button.getAttribute("aria-label"));

// A name that says text, one that says nothing, and a file of a conversation.
for (const [path, encoding, extra] of [["out.txt", "utf-16-le", {}], ["settings.unknownext", "cp936 (GBK)", {}], ["C:/sent/out.txt", "utf-16-le", { readOnly: true, sessionId: "s" }]]) {
  test(`${path} in ${encoding} opens with one request${extra.readOnly ? "" : " and stays in that encoding after an edit"}`, async () => {
    const { controller, asked, puts } = open(path, { text: TEXT, encoding }, extra);
    const view = await render(createElement(DocumentWindow, { projectId: "p", path, ...extra }));
    await settle(view);
    assert.equal(asked.length, 1);
    assert.equal(view.container.querySelector("pre").textContent, TEXT);
    assert.equal(view.container.querySelector("pre").getAttribute("data-binary"), "false");
    assert.equal(buttons(view).includes("Edit"), !extra.readOnly);
    if (!extra.readOnly) {
      await view.act(async () => { controller.update(`${TEXT}\u597d`); await controller.flush(); });
      await settle(view);
      assert.deepEqual([puts[0].text, puts[0].headers["x-document-text"]], [`${TEXT}\u597d`, "true"]);
      assert.equal(controller.getState().snapshot.encoding, encoding);
      assert.equal(view.container.querySelector("pre").textContent, `${TEXT}\u597d`);
    }
    await view.unmount();
  });
}

test("the canvas of an SVG hands over a text, and a picture is not asked for as one", async () => {
  const { controller, puts } = open("drawing.svg", { text: "<svg/>", encoding: "utf-16-le" });
  await controller.load();
  controller.attachRichEditor({ setReadonly() {}, async flushPendingSaves() {}, destroy() {}, save: () => controller.stageRichExport("<svg><g/></svg>") });
  controller.markRichEditorDirty(true);
  await controller.close();
  assert.deepEqual([puts[0].text, puts[0].headers["x-document-text"]], ["<svg><g/></svg>", "true"]);
  const picture = open("photo.png", {});
  const { encoding, bytes } = await picture.controller.load();
  assert.deepEqual([encoding, isTextBlob(bytes), picture.asked[0].includes("text=true")], [undefined, false, false]);
  await picture.controller.close();
});

test("a text of unknown encoding is shown without an editor, and a file that holds no text as binary", async () => {
  const disk = { text: "before", encoding: "utf-8" };
  const { controller } = open("log.txt", disk);
  const view = await render(createElement(DocumentWindow, { projectId: "p", path: "log.txt" }));
  await settle(view);
  const edit = [...view.container.querySelectorAll("button")].find((button) => button.getAttribute("aria-label") === "Edit");
  await view.act(async () => { edit.click(); });
  assert.ok(view.container.querySelector("textarea"));
  Object.assign(disk, { text: TEXT, encoding: "unknown" });
  await view.act(() => controller.refresh());
  await settle(view);
  assert.ok(!view.container.querySelector("textarea"));
  const shown = view.container.querySelector("pre");
  assert.equal(shown.textContent, TEXT);
  assert.equal(shown.parentElement.hidden, false);
  assert.equal(shown.getAttribute("data-writes"), "false");
  assert.ok(!buttons(view).includes("Edit"));
  assert.match(view.container.textContent, /The encoding of this file is not known, so it is read-only here\./);
  disk.encoding = undefined;
  await view.act(() => controller.refresh());
  await settle(view);
  assert.equal(view.container.querySelector("pre").getAttribute("data-binary"), "true");
  Object.assign(disk, { text: "after", encoding: "utf-8" });
  await view.act(() => controller.refresh());
  await settle(view);
  assert.ok(buttons(view).includes("Edit"));
  await view.unmount();
});

test("a refused text and one of unknown encoding are saved as UTF-8 from the notice and then edited", async () => {
  const PAGE = (charset, text) => `<meta charset="${charset}"><p>${text}</p>`;
  const disk = { text: PAGE("gbk", "\u4f60\u597d"), encoding: "gbk", revision: "a".repeat(64) }, puts = [];
  let answer = 200;
  const controller = new DocumentController({ projectId: "p", path: "page.vue", draftStore: new Records(), debounceMs: 60000, maxDebounceMs: 60000, fetchImpl: async (url, init) => {
    if (url.includes("/stat?")) return Response.json({ version: disk.revision });
    if (init?.method === "PUT") {
      const text = await init.body.text(), form = init.headers["x-document-text"];
      puts.push([form, text]);
      if (form === "true" && disk.encoding !== "utf-8") return Response.json({ error: "NOT_IN_ENCODING", message: "no code for it" }, { status: 422 });
      if (answer !== 200) return Response.json({ error: "NOT_STORABLE", message: "a hard link" }, { status: answer });
      Object.assign(disk, { text: text.replace("gbk", "utf-8"), encoding: "utf-8", revision: "b".repeat(64) });
      return Response.json({ ok: true, status: "committed", revision: disk.revision });
    }
    const unknown = disk.encoding === "unknown";
    return new Response(unknown && url.includes("encoding=gb18030") ? disk.chosen : disk.text, { headers: {
      "x-document-revision": disk.revision, "x-document-version": disk.revision, "x-document-encoding": disk.encoding, ...(unknown ? { "x-document-fits": "gb18030,cp1252" } : {}) } });
  } });
  const view = await render(createElement(DocumentWindow, { projectId: "p", path: "page.vue" }));
  await settle(view);
  const notice = () => view.container.querySelector("[data-document-notice]");
  const press = async (label) => { await view.act(async () => { [...notice().querySelectorAll("button")].find((each) => each.textContent === label).click(); }); await settle(view); };
  const mine = PAGE("gbk", "\u{1f600}");
  await view.act(async () => { controller.update(mine); await controller.flush().catch(() => {}); });
  assert.equal(notice().getAttribute("data-document-notice"), "encoding");
  assert.match(notice().textContent, /no code for it/);
  answer = 422;
  await press("Save as UTF-8");
  assert.deepEqual([await controller.currentDraft().text(), notice().getAttribute("data-document-notice"), controller.getState().restoring], [mine, "encoding", false]);
  answer = 200;
  await press("Save as UTF-8");
  assert.deepEqual([notice(), controller.hasLocalChanges(), controller.getState().snapshot.encoding], [null, false, "utf-8"]);
  assert.equal(view.container.querySelector("pre").textContent, PAGE("utf-8", "\u{1f600}"), "the declaration on screen names utf-8");

  Object.assign(disk, { text: "\ufffd\ufffd", chosen: "\u4f60\u597d", encoding: "unknown", revision: "c".repeat(64) });
  await view.act(() => controller.refresh());
  await settle(view);
  puts.length = 0;
  globalThis.__answer = false;
  await press("Save as UTF-8");
  assert.deepEqual([puts, globalThis.__asked.length], [[], 1], "characters are lost only when the person agrees");
  await press("Simplified Chinese (GB18030)");
  assert.equal(notice().querySelector('[aria-label="Read as"]').getAttribute("data-value"), "gb18030");
  assert.equal(view.container.querySelector("pre").textContent, "\u4f60\u597d");
  await press("Save as UTF-8");
  assert.deepEqual([puts, globalThis.__asked.length], [[["utf-8", "\u4f60\u597d"]], 1]);
  assert.equal(notice(), null);
  assert.ok(buttons(view).includes("Edit"));
  await view.unmount();
});

test("a restored version is shown as its text and has its own encoding", async () => {
  const { controller } = open("restored.txt", { text: "now", encoding: "utf-8", earlier: { text: TEXT, encoding: "utf-16-le" } });
  const view = await render(createElement(DocumentWindow, { projectId: "p", path: "restored.txt" }));
  await settle(view);
  await view.act(() => controller.restore("v1"));
  await settle(view);
  assert.equal(controller.getState().snapshot.encoding, "utf-16-le");
  assert.equal(view.container.querySelector("pre").textContent, TEXT);
  await view.unmount();
});

test("a file opened at a line shows its source there until another view is chosen", async () => {
  open("notes.md", { text: "# A\n\nfound", encoding: "utf-8" });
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
