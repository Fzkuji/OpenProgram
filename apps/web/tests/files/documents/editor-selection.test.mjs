// What the plugin in the ONLYOFFICE editor tells about the selection, and what the viewer makes of the Worker's answer.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import vm from "node:vm";
import { installLoader } from "../../_support/load.mjs";

installLoader();
const { editorKind, findPlaces, snapshotRevision } = await import("../../../lib/documents/editor-selection.ts");
const { holdingPlace } = await import("../../../lib/documents/document-places.ts");
const SOURCE = readFileSync(new URL("../../../../../openprogram/programs/applications/office_editor/selection/selection.js", import.meta.url), "utf8");
const PROTOCOL = "onlyoffice-browser-plugin/v1";
const ORIGIN = "http://host-a.office.localhost:1";

/** The plugin in its frame: OpenProgram's page > the editor's host page > the editor > the plugin. */
function plugin(content) {
  const posted = [], listeners = {}, heard = {};
  const top = { get location() { throw new Error("another origin"); } };
  top.parent = top;
  const host = { location: { origin: ORIGIN }, parent: top, postMessage: (message, origin) => posted.push({ message, origin }) };
  const editor = { ...content, location: { origin: ORIGIN }, parent: host, document: { addEventListener: (type, listener) => { heard[type] = listener; } } };
  const window = { location: { origin: ORIGIN }, parent: editor, addEventListener: (type, listener) => { listeners[type] = listener; } };
  vm.runInNewContext(SOURCE, { window, setTimeout, Date, Math, Promise });
  const [{ message: ready, origin }] = posted.splice(0);
  assert.deepEqual([ready.protocol, ready.type, origin], [PROTOCOL, "READY", ORIGIN]);
  const invoke = (more = {}, event = {}) => listeners.message({ source: host, origin: ORIGIN, data: { protocol: PROTOCOL, type: "INVOKE", pluginInstanceId: ready.pluginInstanceId, requestId: "r1", payload: {}, ...more }, ...event });
  return {
    posted, invoke, touch: (isTrusted = true) => heard.pointerdown({ isTrusted }),
    async read(payload) {
      invoke({ payload });
      for (let i = 0; i < 40 && !posted.length; i++) await new Promise((resolve) => setTimeout(resolve, 5));
      const { message } = posted.shift();
      assert.deepEqual([message.type, message.requestId, message.pluginInstanceId, message.ok], ["RESULT", "r1", ready.pluginInstanceId, true]);
      return JSON.parse(JSON.stringify(message.result));
    },
  };
}
const paragraphs = (...texts) => texts.map((words, index) => ({ GetText: () => words, GetInternalId: () => `id${index}` }));
const wordEditor = (all, { chosen, current, text = "", kind = "none" }) => ({
  Asc: { editor: { pluginMethod_GetSelectedText: () => text, pluginMethod_GetSelectionType: () => kind } },
  AscBuilder: { Word: { Api: { GetDocument: () => ({
    GetRangeBySelect: () => chosen ? { GetAllParagraphs: () => chosen } : null, GetCurrentParagraph: () => current, GetAllParagraphs: () => all,
  }) } } },
});

test("Word: the paragraphs of the selection with the nearest ones around them that have words", async () => {
  const all = paragraphs("A", "B", "", "C", "D", "E", "", "F");
  const told = await plugin(wordEditor(all, { chosen: [all[3], all[4]], text: "C\nD", kind: "text" })).read({ editor: "word" });
  assert.deepEqual(told, { touched: true, kind: "text", text: "C\nD", paragraphs: ["C", "D"], before: ["B", "A"], after: ["E", "F"] });
});

test("Word: the cursor counts only after the user did something, and a paragraph of a header has no surroundings", async () => {
  const all = paragraphs("A", "B");
  const at = plugin(wordEditor(all, { current: all[1] }));
  assert.deepEqual(await at.read({ editor: "word" }), { touched: false, kind: "none", text: "", paragraphs: [] });
  at.touch(false);
  assert.equal((await at.read({ editor: "word" })).touched, false, "an event a script made is not the user's");
  at.touch();
  assert.deepEqual(await at.read({ editor: "word" }), { touched: true, kind: "none", text: "", paragraphs: ["B"], before: ["A"], after: [] });
  const header = plugin(wordEditor(all, { chosen: [{ GetText: () => "Internal", GetInternalId: () => "other" }], text: "Internal" }));
  assert.deepEqual(await header.read({ editor: "word" }), { touched: true, kind: "none", text: "Internal", paragraphs: ["Internal"] });
});

test("cells: every selected range is named, and what is typed in a cell is taken into the document first", async () => {
  const closed = [];
  const range = (address) => ({ GetAddress: (...given) => { assert.deepEqual(given, [false, false, "xlA1", false]); return address; }, GetText: () => "North" });
  const editor = (accepted, areas = ["A2:B3", "D5"]) => ({
    Asc: { editor: { asc_closeCellEditor: (cancel) => { closed.push(cancel); return accepted; }, pluginMethod_GetSelectionType: () => "text" } },
    AscBuilder: { Cell: { Api: { GetActiveSheet: () => ({ GetName: () => "Sales 2026", GetRange: (at) => range(at) }),
      GetSelection: () => ({ GetAddress: () => "D5", GetAreas: () => ({ GetCount: () => areas.length, GetItem: (index) => areas[index - 1] ? range(areas[index - 1]) : null }) }) } } },
  });
  const at = plugin(editor(true));
  at.touch();
  assert.deepEqual(await at.read({ editor: "cell", editable: true }), { touched: true, kind: "text", sheet: "Sales 2026", areas: ["A2:B3", "D5"], first: "North" });
  assert.deepEqual(await at.read({ editor: "cell", editable: false }).then((told) => told.areas.length), 2);
  assert.deepEqual(closed, [false], "nothing is closed in a document that is only read");
  assert.equal((await plugin(editor(false)).read({ editor: "cell", editable: true })).busy, true);
});

test("slides: the shape with the cursor is told by all it says, and only while its text is edited", async () => {
  const content = paragraphs("One", "Two");
  let asked = 0;
  const editor = (type, more = {}) => ({
    Asc: { editor: { pluginMethod_GetSelectedText: () => "", pluginMethod_GetSelectedContent: () => "One\nTwo" } },
    AscBuilder: { Slide: { Api: { GetPresentation: () => ({ GetCurSlideIndex: () => 2 }), GetSelection: () => ({ GetType: () => type,
      GetShapes: () => [{ GetContent: () => { asked++; return { GetCurrentParagraph: () => content[1], GetAllParagraphs: () => content }; } }],
      GetSlides: () => [{ GetSlideIndex: () => 0 }, { GetSlideIndex: () => 4 }] }), ...more } } },
  });
  const read = async (...given) => { const at = plugin(editor(...given)); at.touch(); return at.read({ editor: "slide" }); };
  assert.deepEqual(await read("text"), { touched: true, kind: "text", slides: [3], text: "", paragraph: "Two", within: ["One", "Two"] });
  assert.deepEqual([await read("shapes"), asked], [{ touched: true, kind: "shapes", slides: [3], text: "One\nTwo" }, 1]);
  assert.deepEqual(await read("slides"), { touched: true, kind: "slides", slides: [1, 5], text: "" });
});

test("the plugin answers its host alone, and an editor without these functions still answers", async () => {
  const at = plugin({});
  at.invoke({}, { source: {} });
  at.invoke({}, { origin: "http://elsewhere" });
  at.invoke({ pluginInstanceId: "another" });
  at.invoke({ type: "RESULT" });
  await new Promise((resolve) => setTimeout(resolve, 10));
  assert.deepEqual(at.posted, []);
  assert.deepEqual(await at.read({ editor: "word" }), { touched: false, kind: "", text: "", paragraphs: [] });
  assert.deepEqual(await at.read({ editor: "slide" }), { touched: false, kind: "", slides: [], text: "" });
  assert.deepEqual(await at.read({ editor: "cell" }), { touched: false, kind: "", sheet: "", areas: [] });
});

test("the Worker's places get the names the viewer uses, and the content opens beside them", async () => {
  const asked = [];
  const answer = (value) => { globalThis.fetch = async (url, init) => { asked.push([url, JSON.parse(init.body)]); return Response.json({ revision: "r", certain: false, changeable: true, near: "", places: [], ...value }); }; };
  const project = { kind: "project", projectId: "p 1", path: "a/b.xlsx" };
  answer({ certain: true, places: [{ sheet: "Sales 2026", range: "A2:B3", words: "A2: North" }] });
  const cells = await findPlaces(project, { touched: true, sheet: "Sales 2026", areas: ["A2:B3"] });
  assert.deepEqual(cells.places, [{ words: "A2: North", place: "'Sales 2026'!A2:B3", label: ["Cells A2:B3 on “Sales 2026”", "“Sales 2026”的单元格 A2:B3"] }]);
  assert.deepEqual([cells.certain, cells.near, asked[0][0]], [true, { place: { sheet: "Sales 2026", row: 2 } }, "/api/documents/office-place?project_id=p+1&path=a%2Fb.xlsx"]);
  answer({ near: "slide3:p4", places: [{ place: "slide3:p4", words: "x", before: "y" }] });
  const slide = await findPlaces({ kind: "attachment", path: "C:/a.pptx", sessionId: "s", readOnly: true }, { touched: true, slides: [3] });
  assert.deepEqual([slide.places[0].label[0], slide.places[0].before, slide.near], ["Slide 3, paragraph 4", "y", { place: { slide: 3 }, pick: "slide3:p4" }]);
  assert.equal(asked[1][0], "/api/documents/office-place?path=C%3A%2Fa.pptx&session_id=s");
  answer({ near: "p5" });
  assert.deepEqual((await findPlaces(project, { touched: true })).near, { pick: "p5" });
  globalThis.fetch = async () => new Response("", { status: 500 });
  await assert.rejects(findPlaces(project, { touched: true }), /500/);
  assert.deepEqual(["a.docx", "b.ODS", "c.xlsx", "d.pptx", "e.odp", "f.doc"].map(editorKind), ["word", "cell", "cell", "slide", "slide", "word"]);
  assert.deepEqual(["p6", "p9", "slide2", "header1:p1"].map((place) => holdingPlace(["p1", "p5-p6", "slide2", "header2:p1"], place)), ["p5-p6", undefined, "slide2", undefined]);
  assert.equal(await snapshotRevision({ revision: "", bytes: new Blob(["a"]) }), "ca978112ca1bbdcafac231b39a23dc4da786eff8147c4e72b9807785afee48bb");
});
