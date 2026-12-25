// The content of an Office file as the viewer shows it without the ONLYOFFICE editor.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { installLoader, STUBS } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

installLoader({
  replace: {
    // Without the measuring of a real page.
    "/components/ui/popover.tsx": [
      "import { createElement as h } from 'react';",
      "export const Popover = ({ open, children }) => open ? h('div', null, children) : null;",
      "export const PopoverAnchor = () => null;",
      "export const PopoverContent = ({ children }) => h('div', { 'data-slot': 'popover-content' }, children);",
      "export const PopoverTitle = ({ children }) => h('div', null, children);",
    ].join("\n"),
  },
  stubs: {
    "@/lib/chat/resources/target-chat": "export const useDocumentChat = (from) => from ? { key: from, title: 'Quarter' } : null;",
    "@/lib/i18n": STUBS.i18n,
    "@/lib/documents/office-editor": [
      "export const OFFICE_EDITOR_DISABLED = 'office_editor_disabled';",
      "export class IncompleteReadError extends Error {}",
      "export const officeHostAvailability = async () => { globalThis.__asked++; if (globalThis.__officeHost instanceof Error) throw globalThis.__officeHost; return globalThis.__officeHost; };",
      "export const createBoundOfficeEditor = async () => { throw new Error('the editor did not start'); };",
    ].join("\n"),
  },
});
installDom();

const { createElement: h } = await import("react");
const { sheetGrid, columnName, localizedMarks } = await import("../../../lib/documents/office-preview.ts");
const { fileCapabilities, officeCapability } = await import("../../../lib/documents/file-formats.ts");
const { OfficeFallbackPreview } = await import("../../../components/files/preview/office-fallback-preview.tsx");
const { OfficeSurface } = await import("../../../components/files/surfaces/office-surface.tsx");

const settle = () => new Promise((resolve) => setTimeout(resolve, 5));
const identity = { kind: "project", projectId: "p 1", path: "a/b.xlsx" };
const answer = (body, status = 200) => new Response(JSON.stringify(body), { status });
const documentOf = (...texts) => ({ kind: "docx", truncated: false, notes: [], blocks: texts.map((text) => ({ type: "paragraph", text })) });
let requests;
function serve(reply) {
  requests = [];
  globalThis.__asked = 0;
  globalThis.fetch = async (url, init = {}) => { requests.push({ url, init }); return reply(url, init); };
}
async function shown(element) {
  const view = await render(element);
  await view.act(settle);
  await view.act(settle);
  return view;
}

afterEach(() => { document.body.innerHTML = ""; });

test("a merged range is one cell, small gaps are drawn and large ones are counted", () => {
  const cell = (text) => ({ text });
  const { columns, rows } = sheetGrid({ name: "S", hidden: false, truncated: false, comments: [], charts: [],
    rows: [{ row: 1, cells: [cell("Title")] }, { row: 3, cells: [cell("a"), null, cell("c")] }, { row: 50, cells: [cell("z")] }],
    merged: [{ row: 1, column: 1, rows: 2, columns: 9 }, { row: 50, column: 2, rows: 3, columns: 1 }, { row: 20, column: 1, rows: 2, columns: 2 }] });
  assert.equal(columns, 3);
  assert.deepEqual(rows.map((row) => row.gap ?? row.number), [1, 2, 3, 46, 50]);
  assert.deepEqual(rows[0].cells.map((c) => [c.column, c.rows, c.columns]), [[1, 2, 3]]);
  assert.equal(rows[1].cells.length, 0, "the second row belongs to the merged title");
  assert.deepEqual(rows[4].cells.map((c) => c.rows), [undefined, 1, undefined], "a span ends with the rows that are drawn");
  assert.deepEqual([1, 26, 27, 703].map(columnName), ["A", "Z", "AA", "AAA"]);
});

test("a workbook shows its sheets, values, formulas, comments and charts", async () => {
  const sheet = (name, hidden, rows) => ({ name, hidden, rows, truncated: hidden, merged: [], comments: [{ cell: "B2", text: "Ann: Why?" }], charts: ["[chart: Sales]"] });
  serve(() => answer({ kind: "xlsx", truncated: false, sheets: [
    sheet("Old", true, [{ row: 1, cells: [{ text: "hidden value" }] }]),
    sheet("Data", false, [{ row: 1, cells: [{ text: "1,200", formula: "SUM(A2:A3)" }, { text: "", formula: "NOW()" }] }]),
  ] }));
  const view = await shown(h(OfficeFallbackPreview, { identity }));
  assert.equal(requests[0].url, "/api/documents/office-preview?project_id=p+1&path=a%2Fb.xlsx");
  const cells = [...view.container.querySelectorAll("tbody td")];
  assert.deepEqual(cells.map((cell) => [cell.textContent, cell.dataset.tip ?? ""]), [["1,200", "=SUM(A2:A3)"], ["=NOW()", "=NOW()"]]);
  assert.match(view.container.textContent, /B2 Ann: Why\?/);
  const sheets = [...view.container.querySelectorAll('[role="group"][aria-label="Sheets"] button')];
  assert.deepEqual(sheets.map((button) => button.getAttribute("aria-pressed")), ["false", "true"], "a hidden sheet is not the first one shown");
  const button = [...view.container.querySelectorAll("button")].find((item) => item.textContent === "Show formulas");
  await view.act(async () => { button.click(); });
  assert.equal(button.getAttribute("aria-pressed"), "true");
  assert.deepEqual([...view.container.querySelectorAll("tbody td")].map((cell) => cell.textContent), ["=SUM(A2:A3)", "=NOW()"]);
  await view.act(async () => { sheets[0].click(); });
  assert.match(view.container.textContent, /hidden value[\s\S]*Only the first rows/);
  await view.unmount();
});

test("a link's sheet and row, and its slide, are the ones shown", async () => {
  const prototype = window.HTMLElement.prototype, before = Object.getOwnPropertyDescriptor(prototype, "scrollIntoView");
  const went = [];
  Object.defineProperty(prototype, "scrollIntoView", { configurable: true, value() { went.push(this.dataset.row ?? this.dataset.slide); } });
  try {
    const sheet = (name) => ({ name, hidden: false, truncated: false, merged: [], comments: [], charts: [],
      rows: [{ row: 1, cells: [{ text: "Head" }] }, { row: 7, cells: [{ text: `${name} seven` }] }] });
    serve(() => answer({ kind: "xlsx", truncated: false, sheets: [sheet("First"), sheet("Costs")] }));
    let view = await shown(h(OfficeFallbackPreview, { identity, place: { sheet: "Costs", row: 5 } }));
    assert.match(view.container.textContent, /Costs seven/);
    assert.deepEqual(went, ["5"], "an empty row between is drawn too");
    await view.act(async () => { [...view.container.querySelectorAll('[role="group"] button')][0].click(); });
    assert.match(view.container.textContent, /First seven/, "the person can still go to another sheet");
    await view.unmount();
    went.length = 0;
    const slide = (index) => ({ index, title: `Slide title ${index}`, hidden: false, blocks: [], notes: "" });
    serve(() => answer({ kind: "pptx", truncated: false, slides: [slide(1), slide(2), slide(3)] }));
    view = await shown(h(OfficeFallbackPreview, { identity, place: { slide: 3 } }));
    assert.deepEqual(went, ["3"]);
    await view.unmount();
  } finally { if (before) Object.defineProperty(prototype, "scrollIntoView", before); else delete prototype.scrollIntoView; }
});

test("the reason of a file without content is said, and only a failed request offers Retry", async () => {
  serve(() => answer({ error: "x", code: "password" }, 422));
  let view = await shown(h(OfficeFallbackPreview, { identity }));
  assert.match(view.container.querySelector('[role="alert"]').textContent, /protected by a password/);
  assert.equal(view.container.querySelector("button"), null);
  await view.unmount();

  let calls = 0;
  serve(() => calls++ ? answer(documentOf("Hello")) : answer({}, 503));
  view = await shown(h(OfficeFallbackPreview, { identity }));
  await view.act(async () => { view.container.querySelector("button").click(); await settle(); });
  await view.act(settle);
  assert.match(view.container.textContent, /Hello/);
  await view.unmount();
});

test("a sheet that is a chart alone is not called empty, and a file that only has the name of one is named", async () => {
  serve(() => answer({ kind: "xlsx", truncated: false, sheets: [
    { name: "Plot", hidden: false, truncated: false, rows: [], merged: [], comments: [], charts: [{ title: "Sales", series: ["2026", ""], rows: [["North", "4", ""], ["South", "2.5", "1"]] }] }] }));
  let view = await shown(h(OfficeFallbackPreview, { identity }));
  assert.equal(view.container.querySelector("caption").textContent, "Values of the chart “Sales”");
  assert.deepEqual([...view.container.querySelectorAll("tr")].map((row) => [...row.children].map((cell) => cell.textContent)),
    [["", "2026", "Series"], ["North", "4", ""], ["South", "2.5", "1"]]);
  assert.doesNotMatch(view.container.textContent, /Empty sheet/);
  assert.equal(view.container.querySelector("button"), null, "nothing to choose and no formula to show");
  await view.unmount();
  serve(() => answer({ error: "x", code: "unsupported" }, 415));
  view = await shown(h(OfficeFallbackPreview, { identity }));
  assert.match(view.container.textContent, /not an Office document/);
  await view.unmount();
});

test("the reader's marks are in the language of the interface, and the file's own words stay", () => {
  const zh = (_en, chinese) => chinese;
  assert.equal(localizedMarks("See [image: Logo] and [comment 2] [chart]", zh), "See [图片: Logo] and [批注 2] [图表]");
  assert.equal(localizedMarks("[page header] Top [images] [image", zh), "[页眉] Top [images] [image");
  assert.match(localizedMarks("[the document has tracked changes; the text above reads as if all are accepted]", zh), /修订/);
  assert.equal(localizedMarks("[image: Logo]", (en) => en), "[image: Logo]");
});

test("an earlier version is read from its own bytes, not from the file as it is now", async () => {
  serve((_url, init) => answer(documentOf(init.method === "POST" ? "as it was" : "as it is")));
  globalThis.__officeHost = { available: false, reason: "office_editor_disabled" };
  const bytes = new Blob(["old"]);
  const props = { controller: { identity: { ...identity, path: "a.docx" } }, bytes, path: "a.docx", readOnly: true, mode: "preview" };
  let view = await shown(h(OfficeSurface, props));
  await view.act(settle);
  assert.match(view.container.textContent, /ONLYOFFICE is turned off[\s\S]*as it is/);
  await view.act(async () => { [...view.container.querySelectorAll("button")].find((item) => item.textContent === "Open Applications").click(); });
  assert.deepEqual(globalThis.__routerCalls.at(-1), ["push", "/applications"]);
  await view.unmount();
  view = await shown(h(OfficeSurface, { ...props, controller: { ...props.controller, hasLocalChanges: () => true } }));
  await view.act(settle);
  assert.match(view.container.textContent, /as it was/, "edits that are not saved yet are shown");
  await view.unmount();
  view = await shown(h(OfficeSurface, { ...props, earlier: true }));
  await view.act(settle);
  assert.match(view.container.textContent, /as it was/);
  assert.deepEqual([requests.at(-1).url, requests.at(-1).init.body], ["/api/documents/office-preview?path=a.docx", bytes]);
  await view.unmount();
});

test("the content stands in for an editor that does not start, and for formats the editor is not asked about", async () => {
  serve(() => answer(documentOf("Hello")));
  globalThis.__officeHost = { available: true, hostUrl: "/host" };
  const props = { controller: { identity }, bytes: new Blob([]), readOnly: true, mode: "preview" };
  let view = await shown(h(OfficeSurface, { ...props, path: "a.docx" }));
  await view.act(settle);
  assert.match(view.container.textContent, /the editor did not start[\s\S]*Retry[\s\S]*Hello/);
  await view.unmount();
  globalThis.__officeHost = new Error("local_client_required");
  view = await shown(h(OfficeSurface, { ...props, path: "a.docx" }));
  await view.act(settle);
  assert.match(view.container.textContent, /can be edited on the computer that runs OpenProgram[\s\S]*Hello/);
  assert.doesNotMatch(view.container.textContent, /local_client|Retry/);
  await view.unmount();
  globalThis.__asked = 0;
  view = await shown(h(OfficeSurface, { ...props, path: "a.rtf" }));
  assert.match(view.container.textContent, /Hello/);
  assert.equal(globalThis.__asked, 0);
  await view.unmount();
  for (const name of ["a.docm", "a.xlsm", "a.ppsx", "a.rtf", "a.wps"]) {
    assert.equal(fileCapabilities(name).preview, "office", name);
    assert.equal(officeCapability(name), null, name);
  }
  assert.equal(fileCapabilities("graph.dot").preview, "download", "a Graphviz file has this suffix too");
});

globalThis.getComputedStyle ??= () => ({ overflowY: "visible" });
window.getSelection = () => ({ isCollapsed: true, removeAllRanges() {}, toString: () => "" });
const pointer = (type, target, init = {}) => {
  const event = new window.Event(type, { bubbles: true, cancelable: true });
  Object.assign(event, { button: 0, buttons: 1, clientX: 5, clientY: 5, pointerType: "mouse", shiftKey: false, ...init });
  target.dispatchEvent(event);
};
const key = (target, name, init = {}) => {
  const event = new window.Event("keydown", { bubbles: true, cancelable: true });
  Object.assign(event, { key: name, altKey: false, metaKey: false, ctrlKey: false, shiftKey: false, ...init });
  target.dispatchEvent(event);
};
const picked = (view) => [...view.container.querySelectorAll("[data-picked]")].map((item) => item.dataset.pick);
const asker = () => {
  const asked = [];
  return { asked, requests: { openedFrom: "s1", typed: { read: () => "", keep() {} }, ask: async (...args) => { asked.push(args); return ""; } } };
};

test("a place is picked with a click, Shift and a click or the keys, and the request names it", async () => {
  serve(() => answer({ kind: "docx", truncated: false, changeable: true, notes: [], blocks: [
    { type: "heading", level: 1, text: "Title", place: "p1" }, { type: "paragraph", text: "One", place: "p2" },
    { type: "table", rows: [["a", "b"]], places: [["p3", "p4"]] }, { type: "paragraph", text: "Two", place: "p5" }] }));
  const { asked, requests } = asker();
  const view = await shown(h(OfficeFallbackPreview, { identity: { ...identity, path: "a.docx" }, requests, asking: true }));
  assert.match(view.container.textContent, /Click a paragraph/);
  const at = (place) => view.container.querySelector(`[data-pick="${place}"]`);
  const click = (place, init) => view.act(async () => { pointer("pointerdown", at(place), init); pointer("pointerup", at(place), init); await settle(); });
  await click("p2");
  assert.deepEqual(picked(view), ["p2"]);
  await click("p5", { shiftKey: true });
  assert.deepEqual(picked(view), ["p2", "p3", "p4", "p5"]);
  await view.act(async () => { key(at("p5"), "Escape"); });
  assert.deepEqual(picked(view), []);
  await view.act(async () => { key(at("p5"), "ArrowUp"); });
  assert.equal(at("p4").getAttribute("tabindex"), "0");
  await view.act(async () => { key(at("p4"), "ArrowUp", { shiftKey: true }); });
  assert.deepEqual(picked(view), ["p3", "p4"]);
  await view.act(async () => { key(at("p3"), "Enter"); await settle(); });
  const card = document.querySelector('[data-slot="popover-content"]');
  assert.match(card.textContent, /Paragraphs 3–4[\s\S]*a\nb[\s\S]*Goes to “Quarter”/);
  const field = card.querySelector("textarea");
  await view.act(async () => { field[Object.keys(field).find((name) => name.startsWith("__reactProps"))].onChange({ target: { value: "Swap them" } }); });
  await view.act(async () => { [...card.querySelectorAll("button")].find((item) => item.textContent === "Send").click(); await settle(); });
  assert.equal(asked.length, 1);
  assert.deepEqual([asked[0][0].place, asked[0][1], asked[0][2]], ["p3-p4", "Swap them", "send"]);
  assert.deepEqual(picked(view), [], "the request is on its way");
  await view.unmount();
});

test("a finger picks a range with two taps", async () => {
  serve(() => answer({ kind: "docx", truncated: false, changeable: true, notes: [], blocks: ["p1", "p2", "p3"].map((place) => ({ type: "paragraph", text: place, place })) }));
  const { requests } = asker();
  const view = await shown(h(OfficeFallbackPreview, { identity: { ...identity, path: "a.docx" }, requests, asking: true }));
  globalThis.requestAnimationFrame ??= (work) => setTimeout(work, 0);
  const tap = (place) => view.act(async () => {
    const target = view.container.querySelector(`[data-pick="${place}"]`);
    for (const type of ["pointerdown", "pointerup"]) pointer(type, target, { pointerType: "touch" });
    await new Promise((resolve) => setTimeout(resolve, 30));
  });
  const range = () => [...document.querySelectorAll("button")].find((item) => item.textContent === "Select a range");
  await tap("p1");
  assert.ok(range());
  await view.act(async () => { range().click(); });
  assert.equal(range(), undefined);
  await tap("p3");
  assert.deepEqual(picked(view), ["p1", "p2", "p3"]);
  await tap("p2");
  assert.deepEqual(picked(view), ["p2"], "the next tap picks one place again");
  await view.unmount();
});

test("a format that cannot be changed says so, and nothing is picked", async () => {
  serve(() => answer({ ...documentOf("Hello"), changeable: false }));
  const view = await shown(h(OfficeFallbackPreview, { identity: { ...identity, path: "a.doc" }, requests: asker().requests, asking: true }));
  assert.match(view.container.textContent, /cannot be changed here/);
  assert.equal(view.container.querySelector("[tabindex]"), null);
  await view.unmount();
});

test("after a change the places that differ are marked, with what they said before", async () => {
  const now = { kind: "docx", truncated: false, changeable: true, notes: [], blocks: [{ type: "paragraph", text: "One", place: "p1" }, { type: "paragraph", text: "2026", place: "p2" }] };
  serve((_url, init) => answer(init.method === "POST" ? { ...now, blocks: [...now.blocks.slice(0, 1), { type: "paragraph", text: "2025" }, { type: "paragraph", text: "Gone" }] } : now));
  const view = await shown(h(OfficeFallbackPreview, { identity: { ...identity, path: "a.docx" }, requests: asker().requests, before: new Blob(["x"]) }));
  await view.act(settle);
  assert.match(view.container.textContent, /2 places differ from before/);
  assert.equal(requests.find((item) => item.init.method === "POST").url, "/api/documents/office-preview?path=a.docx&looks=true");
  const marks = [...view.container.querySelectorAll("[data-changed]")].map((item) => item.textContent);
  assert.deepEqual(marks, ["2026Before: 2025", "Removed: Gone"]);
  await view.unmount();
});

test("a change of the look alone is marked where it is", async () => {
  const now = { kind: "docx", truncated: false, changeable: true, notes: [], blocks: [{ type: "paragraph", text: "One", place: "p1" }, { type: "paragraph", text: "Two", place: "p2" }] };
  serve((_url, init) => answer({ ...now, looks: { p1: "a", p2: init.method === "POST" ? "b" : "c" } }));
  const view = await shown(h(OfficeFallbackPreview, { identity: { ...identity, path: "a.docx" }, requests: asker().requests, before: new Blob(["x"]) }));
  await view.act(settle);
  assert.match(view.container.textContent, /the look of 1 place was changed/);
  assert.deepEqual([...view.container.querySelectorAll("[data-changed]")].map((item) => item.textContent), ["TwoIts look was changed."]);
  await view.unmount();
});
