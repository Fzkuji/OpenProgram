// Asking for a change in a document's window, what the window shows once the file changed, taking it back, and a translation.
import assert from "node:assert/strict";
import { test } from "node:test";
import { installLoader, STUBS } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

const nothing = (name) => `export const ${name} = () => null;`;
installLoader({
  replace: {
    "/components/ui/popover.tsx": [
      "import { createElement as h } from 'react';",
      "export const Popover = ({ open, children }) => open ? h('div', null, children) : null;",
      "export const PopoverAnchor = () => null;",
      "export const PopoverContent = ({ children }) => h('div', { 'data-slot': 'popover-content' }, children);",
      "export const PopoverTitle = ({ children }) => h('div', null, children);",
      "export const PopoverDescription = PopoverTitle;",
    ].join("\n"),
    "/components/ui/command.tsx": "import { createElement as h, forwardRef } from 'react'; export const Command = forwardRef(({ children }, ref) => h('div', { ref }, children)); export const CommandList = ({ children }) => h('div', null, children); export const CommandItem = ({ value, onSelect, children }) => h('button', { type: 'button', 'aria-label': value, onClick: onSelect }, children);",
    "/components/ui/dialog.tsx": [
      "import { createElement as h } from 'react';",
      "export const Dialog = ({ open, children }) => open ? h('div', { role: 'dialog' }, children) : null;",
      ...["DialogContent", "DialogHeader", "DialogTitle", "DialogDescription", "DialogFooter"].map((name) => `export const ${name} = ({ children }) => h('div', null, children);`),
    ].join("\n"),
    "/components/ui/select.tsx": "import { createElement as h } from 'react'; export const SimpleSelect = ({ value, onValueChange, options }) => h('div', { 'data-value': value }, options.map((item) => h('button', { key: item.value, type: 'button', onClick: () => onValueChange(item.value) }, item.label)));",
  },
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
    "@/lib/files/open-html-page": "export const openHtmlPage = () => {}; export const projectFileAbsolutePath = async (_id, path) => `/work/${path}`;",
    "@/lib/chat/resources/target-chat": "const chat = (from) => from ? { key: from, title: 'Quarter' } : null; export const useDocumentChat = chat; export const documentChat = chat;",
    "@/lib/chat/send/document-request": "export const deliverRequest = (...args) => { globalThis.__delivered.push(args); return args[0] ? args[3] === 'send' ? 'sent' : 'added' : 'new'; };",
    "@/lib/prefs/settings-cache": "export const useSettingsData = () => globalThis.__unread !== undefined ? undefined : ({ settings: [{ key: 'documents.language', value: 'German' }, { key: 'documents.glossary', value: 'Umsatz = revenue' }] }); export const useSettingsFailure = () => globalThis.__unread ?? ''; export const setCachedSettings = () => {}; export const prefetchSettings = async () => {};",
    "../file-viewer": "export const EditorArea = () => null; export const NumberedCode = () => null; export const FileViewer = () => null;",
    "./office-surface": "export const OfficeSurface = (props) => { globalThis.__office = props; return null; };",
    "./pdf-surface": "export const PdfSurface = ({ requests, asking, before }) => { globalThis.__pdf = { requests, asking, before }; return null; };",
    "./raster-surface": nothing("RasterSurface"),
  },
});
installDom();
window.getSelection = () => ({ isCollapsed: true, removeAllRanges() {}, toString: () => "" });
globalThis.getComputedStyle ??= () => ({ overflowY: "visible" });

const { createElement } = await import("react");
const { DocumentWindow } = await import("../../../components/files/surfaces/document-window.tsx");
const { getOrCreateDocumentController } = await import("../../../lib/files/document/document-controller.ts");
const { follow } = await import("../../../lib/files/document/asked-change.ts");
const { offeredLanguage, canTranslate } = await import("../../../lib/documents/translation.ts");
const { MemoryDraftStore } = await import("../../../lib/files/drafts/file-draft-store.ts");
const { setDraftStoreAdapterForTests } = await import("../../../lib/files/drafts/file-drafts.ts");
setDraftStoreAdapterForTests(new MemoryDraftStore());

/** The Worker: one file whose text is a paragraph of a document, and every save of it. */
function worker(first) {
  const disk = { text: first, version: 1, saved: [], settings: [], selections: [] };
  const revision = (text) => [...text].reduce((sum, letter) => (sum * 31 + letter.charCodeAt(0)) >>> 0, 7).toString(16).padStart(64, "0");
  globalThis.fetch = async (url, init = {}) => {
    const address = String(url);
    if (address.startsWith("/api/settings")) { disk.settings.push(JSON.parse(init.body)); return Response.json({ value: JSON.parse(init.body).value }); }
    if (address.includes("/office-place")) {
      disk.selections.push(JSON.parse(init.body));
      if (!disk.found) return new Response("", { status: 500 });
      return Response.json({ revision: revision(disk.text), changeable: true, certain: false, near: "", places: [], ...disk.found });
    }
    if (address.includes("/office-preview")) {
      const text = init.method === "POST" ? await init.body.text() : disk.text;
      return Response.json({ kind: "docx", truncated: false, changeable: true, notes: [], blocks: [{ type: "paragraph", text, place: "p1" }] });
    }
    if (address.includes("/stat?")) return Response.json({ version: String(disk.version), watch: "w" });
    if (init.method === "PUT") {
      disk.text = await init.body.text(); disk.version++; disk.saved.push(disk.text);
      return Response.json({ ok: true, status: "committed", revision: revision(disk.text) });
    }
    return new Response(disk.text, { headers: { "x-document-revision": revision(disk.text), "x-document-version": String(disk.version) } });
  };
  return disk;
}
class Records { async get() { return null; } async put() { return 1; } async delete() {} }
const open = (path, more = {}) => {
  getOrCreateDocumentController({ projectId: "p", path, draftStore: new Records() });
  return render(createElement(DocumentWindow, { projectId: "p", path, ...more }));
};
const settle = (view) => view.act(async () => { for (let i = 0; i < 12; i++) await new Promise((resolve) => setTimeout(resolve, 2)); });
const button = (view, name) => [...view.container.querySelectorAll("button")].find((item) => (item.getAttribute("aria-label") ?? item.textContent) === name);
const press = async (view, name) => { const found = button(view, name); assert.ok(found, `a button ${name}`); await view.act(async () => { found.click(); }); await settle(view); };
const change = (field, value) => field[Object.keys(field).find((name) => name.startsWith("__reactProps"))].onChange({ target: { value } });

test("a request is sent with the place, the change shows by itself, and Undo writes the earlier file back", async () => {
  globalThis.__delivered = [];
  const disk = worker("Sales fell");
  const view = await open("report.docx", { previewSessionId: "s1" });
  await settle(view);
  await press(view, "Ask for a change");
  assert.match(view.container.textContent, /Click a paragraph[\s\S]*Sales fell/);
  const paragraph = view.container.querySelector('[data-pick="p1"]');
  await view.act(async () => { const event = new window.Event("keydown", { bubbles: true, cancelable: true }); Object.assign(event, { key: "Enter" }); paragraph.dispatchEvent(event); });
  await view.act(async () => { change(document.querySelector("textarea"), "Say that they rose"); });
  await press(view, "Send");
  const [chat, project, message, how] = globalThis.__delivered[0];
  assert.deepEqual([chat, project, how], ["s1", "p", "send"]);
  assert.match(message, /Change this place in `\/work\/report\.docx`[\s\S]*Say that they rose[\s\S]*Place: `p1`[\s\S]*> Sales fell/);

  Object.assign(disk, { text: "Sales rose", version: 2 });
  const controller = getOrCreateDocumentController({ projectId: "p", path: "report.docx" });
  await view.act(() => controller.checkForUpdates());
  await settle(view);
  assert.match(view.container.textContent, /This document was changed\.[\s\S]*1 place differs from before[\s\S]*Sales roseBefore: Sales fell/);
  await press(view, "Undo");
  assert.deepEqual([disk.saved, disk.text], [["Sales fell"], "Sales fell"]);
  assert.doesNotMatch(view.container.textContent, /was changed|differs/);
  await view.unmount();
});

/** The document in the editor, with what is selected in it and what the Worker finds for that. */
async function inEditor(path, text, found, selection = { touched: true, paragraphs: [text] }) {
  globalThis.__delivered = [];
  const disk = worker(text);
  disk.found = found;
  const view = await open(path, { previewSessionId: "s1" });
  await settle(view);
  const controller = getOrCreateDocumentController({ projectId: "p", path });
  await view.act(async () => { globalThis.__office.onEditor(async () => typeof selection === "function" ? selection() : selection); });
  return { disk, view, controller };
}
const PLACE = { place: "p3", words: "Sales fell" };

test("the place selected in the editor gets the request, over the editor, once the user's edits are saved", async () => {
  const { disk, view, controller } = await inEditor("placed.docx", "Sales fell", { certain: true, places: [PLACE] });
  await view.act(async () => { controller.update("Sales fell a lot"); });
  await press(view, "Ask for a change");
  assert.deepEqual([disk.saved, disk.selections.length], [["Sales fell a lot"], 1], "the file that is looked at holds the edits");
  assert.match(view.container.textContent, /Paragraph 3[\s\S]*Sales fell/);
  assert.equal(view.container.querySelector("[data-pick]"), null, "the content does not cover the editor");
  assert.ok(view.container.querySelector("[inert]"), "an edit now would move the place");
  await view.act(async () => { change(view.container.querySelector("textarea"), "Say that they rose"); });
  await press(view, "Send");
  assert.match(globalThis.__delivered[0][2], /Say that they rose[\s\S]*Place: `p3`[\s\S]*> Sales fell/);
  assert.equal(view.container.querySelector("textarea"), null);
  Object.assign(disk, { text: "Sales rose", version: 9 });
  await view.act(() => controller.checkForUpdates());
  await settle(view);
  assert.match(view.container.textContent, /This document was changed\./);
  await view.unmount();
});

test("of several places the user chooses one, or picks another in the content", async () => {
  const { view } = await inEditor("several.docx", "Total", { places: [{ place: "p2", words: "Total", after: "12" }, { place: "p5", words: "Total", before: "Costs" }] });
  await press(view, "Ask for a change");
  assert.match(view.container.textContent, /Which place is meant\?[\s\S]*Before “12”[\s\S]*After “Costs”/);
  assert.equal(view.container.querySelector("textarea"), null);
  await press(view, "p5");
  await view.act(async () => { change(view.container.querySelector("textarea"), "Bold"); });
  await press(view, "Send");
  assert.match(globalThis.__delivered[0][2], /Place: `p5`/);
  await press(view, "Ask for a change");
  await press(view, "another place");
  assert.ok(view.container.querySelector('[data-pick="p1"]'), "the content to pick from");
  await view.unmount();
});

test("without a place, or without an answer, the content opens and says why", async () => {
  const { disk, view } = await inEditor("none.docx", "One", { places: [], near: "p1" });
  await press(view, "Ask for a change");
  assert.match(view.container.textContent, /could not be found in the file for certain[\s\S]*Click a paragraph/);
  await press(view, "Ask for a change");
  assert.equal(view.container.querySelector("[data-pick]"), null, "back in the editor");
  disk.found = null;
  await press(view, "Ask for a change");
  assert.match(view.container.textContent, /could not be looked up/);
  await press(view, "Ask for a change");
  await view.act(async () => { globalThis.__office.onEditor(async () => { throw new Error("no answer"); }); });
  await press(view, "Ask for a change");
  assert.match(view.container.textContent, /did not tell what is selected/);
  await press(view, "Ask for a change");
  await view.act(async () => { globalThis.__office.onEditor(async () => ({ touched: false })); });
  await press(view, "Ask for a change");
  assert.match(view.container.textContent, /Click a paragraph/);
  assert.doesNotMatch(view.container.textContent, /could not|did not/);
  assert.equal(disk.selections.length, 2);
  await view.unmount();
});

test("a file that is not the one in the editor any more gets no request, and an unfinished cell is finished first", async () => {
  const { disk, view, controller } = await inEditor("moved.docx", "One", { certain: true, places: [PLACE] });
  Object.assign(disk, { text: "Zero\nOne", version: 2 });
  await press(view, "Ask for a change");
  assert.match(view.container.textContent, /has changed and was read again/);
  assert.equal(view.container.querySelector("textarea"), null);
  assert.equal(await controller.getState().snapshot.bytes.text(), "Zero\nOne", "the editor opens the file as it is now");
  await view.act(async () => { globalThis.__office.onEditor(async () => ({ touched: true })); });
  await press(view, "Ask for a change");
  await view.act(async () => { change(view.container.querySelector("textarea"), "Two"); });
  Object.assign(disk, { text: "One", version: 3 });
  await press(view, "Send");
  assert.deepEqual(globalThis.__delivered, []);
  assert.match(view.container.textContent, /has changed and was read again/);
  await view.act(async () => { globalThis.__office.onEditor(async () => ({ touched: true })); });
  await press(view, "Ask for a change");
  assert.equal(view.container.querySelector("textarea").value, "Two", "what was typed stays");
  await press(view, "Ask for a change");
  await view.act(async () => { globalThis.__office.onEditor(async () => ({ touched: true, busy: true })); });
  await press(view, "Ask for a change");
  assert.match(view.container.textContent, /Finish the cell/);
  await view.unmount();
});

test("asking again while the place is looked for stops it", async () => {
  let tell;
  const { disk, view } = await inEditor("slow.docx", "One", { certain: true, places: [PLACE] }, () => new Promise((resolve) => { tell = resolve; }));
  await press(view, "Ask for a change");
  assert.ok(view.container.querySelector("[inert]"));
  await press(view, "Ask for a change");
  await view.act(async () => { tell({ touched: true }); });
  await settle(view);
  assert.deepEqual([disk.selections, view.container.querySelector("textarea"), view.container.querySelector("[inert]")], [[], null, null]);
  await view.unmount();
});

test("a change nobody asked for from here is shown when the user wants to see it, and kept", async () => {
  const disk = worker("One");
  const view = await open("other.docx");
  await settle(view);
  Object.assign(disk, { text: "Two", version: 2 });
  await view.act(() => getOrCreateDocumentController({ projectId: "p", path: "other.docx" }).checkForUpdates());
  await settle(view);
  assert.match(view.container.textContent, /File changed on disk\./);
  await press(view, "Show what changed");
  assert.match(view.container.textContent, /TwoBefore: One/);
  await press(view, "Keep");
  assert.doesNotMatch(view.container.textContent, /Before:|was changed/);
  assert.deepEqual(disk.saved, []);
  await view.unmount();
});

test("a translation is asked for with a language and the terms, in a new conversation when none is open", async () => {
  globalThis.__delivered = [];
  const disk = worker("One");
  const view = await open("plan.pdf");
  await settle(view);
  await press(view, "Translate…");
  await settle(view);
  const dialog = view.container.querySelector('[role="dialog"]');
  assert.match(dialog.textContent, /Makes a Word file beside plan\.pdf/);
  assert.equal(dialog.querySelector("[data-value]").dataset.value, "German");
  await press(view, "French");
  await view.act(async () => { change(dialog.querySelector("textarea"), "Umsatz = turnover"); });
  const form = dialog.querySelector("form");
  await view.act(async () => { form[Object.keys(form).find((name) => name.startsWith("__reactProps"))].onSubmit({ preventDefault() {} }); });
  await settle(view);
  assert.deepEqual(globalThis.__delivered, [[null, "p", "Translate `/work/plan.pdf` into French with the translate_document tool.", "send"]]);
  assert.deepEqual(disk.settings, [{ key: "documents.glossary", value: "Umsatz = turnover" }, { key: "documents.language", value: "French" }]);
  assert.equal(view.container.querySelector('[role="dialog"]'), null);
  assert.equal(typeof globalThis.__pdf.requests.ask, "function", "words selected in a PDF can be asked to change too");
  await view.unmount();
});

test("terms typed while the kept ones cannot be read go into the message and replace nothing", async () => {
  globalThis.__delivered = [];
  const disk = worker("One");
  globalThis.__unread = "";
  const view = await open("terms.docx", { previewSessionId: "s1" });
  try {
    await settle(view);
    await press(view, "Translate…");
    await settle(view);
    assert.equal(view.container.querySelector("textarea").disabled, true, "the field waits for the kept terms");
    globalThis.__unread = "unreachable";
    await press(view, "French");
    const field = view.container.querySelector("textarea");
    assert.equal(field.disabled, false);
    assert.match(view.container.textContent, /could not be read/);
    await view.act(async () => { change(field, "Umsatz = turnover"); });
    const form = view.container.querySelector("form");
    await view.act(async () => { form[Object.keys(form).find((name) => name.startsWith("__reactProps"))].onSubmit({ preventDefault() {} }); });
    await settle(view);
    assert.match(globalThis.__delivered[0][2], /into French[\s\S]*Use these terms:\nUmsatz = turnover/);
    assert.deepEqual(disk.settings, []);
  } finally { delete globalThis.__unread; await view.unmount(); }
});

test("a change from elsewhere before the request is not taken back with it, and one that cannot be read is offered again", async () => {
  globalThis.__delivered = [];
  const disk = worker("One");
  const view = await open("shared.docx", { previewSessionId: "s1" });
  await settle(view);
  await press(view, "Ask for a change");
  const controller = getOrCreateDocumentController({ projectId: "p", path: "shared.docx" });
  Object.assign(disk, { text: "One and a half", version: 2 });
  await view.act(() => controller.checkForUpdates());
  await settle(view);
  const paragraph = view.container.querySelector('[data-pick="p1"]');
  await view.act(async () => { const event = new window.Event("keydown", { bubbles: true, cancelable: true }); Object.assign(event, { key: "Enter" }); paragraph.dispatchEvent(event); });
  await view.act(async () => { change(document.querySelector("textarea"), "Make it two"); });
  await press(view, "Send");
  assert.equal(globalThis.__delivered.length, 1);
  Object.assign(disk, { text: "Two", version: 3 });
  const answer = globalThis.fetch;
  globalThis.fetch = async (url, init) => String(url).includes("/stat?") || String(url).startsWith("/api/settings") ? answer(url, init) : Promise.reject(new TypeError("offline"));
  await view.act(() => controller.checkForUpdates());
  await settle(view);
  assert.match(view.container.textContent, /File changed\. Refresh[\s\S]*offline/);
  globalThis.fetch = answer;
  await press(view, "Refresh");
  await press(view, "Undo");
  assert.equal(disk.text, "One and a half");
  await view.unmount();
});

test("a text file has neither, and a format the tool does not take is not offered for translation", async () => {
  worker("a");
  const view = await open("a.txt");
  await settle(view);
  assert.equal(button(view, "Ask for a change"), undefined);
  await view.unmount();
  assert.deepEqual([canTranslate("a.odt"), canTranslate("A.PPTX")], [false, true]);
  assert.deepEqual([offeredLanguage("", "zh"), offeredLanguage("德语", "en"), offeredLanguage("Latin", "en")], ["Simplified Chinese", "German", "Latin"]);
});

test("edits of the user's own are never taken back with the change", () => {
  const at = (revision) => ({ revision, bytes: new Blob([revision]) });
  const asked = { before: at("a") };
  assert.equal(follow(asked, asked.before, false), asked);
  assert.deepEqual(follow(asked, at("b"), true).before.revision, "b", "an edit before the change is what Undo goes back to");
  const changed = follow(asked, at("c"), false);
  assert.equal(changed.after, "c");
  assert.equal(follow(changed, at("d"), true), null, "an edit after it ends the offer");
  assert.equal(follow(changed, at("e"), false).before.revision, "a", "a second change of the agent belongs to the first");
  assert.equal(follow(changed, at("a"), false).after, undefined);
});
