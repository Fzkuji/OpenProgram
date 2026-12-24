// The content of an Office file as the viewer shows it without the ONLYOFFICE editor.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { installLoader, STUBS } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

installLoader({
  stubs: {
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
  assert.deepEqual(cells.map((cell) => [cell.textContent, cell.title]), [["1,200", "=SUM(A2:A3)"], ["=NOW()", "=NOW()"]]);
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
