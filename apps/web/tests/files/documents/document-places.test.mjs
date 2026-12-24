// The places the viewer lets the user pick, the message that names one, and what is marked after a change.
import assert from "node:assert/strict";
import { test } from "node:test";
import { cellPlaces, changeMessage, copiedCells, joinPlaces, pdfPlace, placeName, textPlaces, translateMessage } from "../../../lib/documents/document-places.ts";
import { align, blockKey, cellKey, documentChanges, newLines } from "../../../lib/documents/document-changes.ts";

const en = (value) => value;
const zh = (_en, value) => value;
const paragraph = (text, place) => ({ type: "paragraph", text, place });
const docx = (blocks, notes = [], note_places = []) => ({ kind: "docx", truncated: false, changeable: true, blocks, notes, note_places });

test("paragraphs from the first to the last are one place, with their words", () => {
  const model = textPlaces(docx([
    paragraph("One", "p1"), { type: "table", rows: [["a", "b"]], places: [["p2", "p3-p4"]] }, { type: "chart", chart: { title: "", series: [], rows: [] } }, paragraph("Two", "p6"),
  ], ["[footnote 1] Why"], ["footnotes:p2"]));
  assert.deepEqual(model.ids, ["p1", "p2", "p3-p4", "p6", "footnotes:p2"]);
  assert.deepEqual(model.pick("p6", "p2"), { place: "p2-p6", label: ["Paragraphs 2–6", "第 2–6 段"], words: "a\nb\nTwo" });
  assert.equal(model.pick("p1", "footnotes:p2").place, "footnotes:p2", "two parts are not one place");
  assert.deepEqual([model.step("p1", "ArrowDown"), model.step("p1", "ArrowUp"), model.step("footnotes:p2", "ArrowDown")], ["p2", null, null]);
  assert.equal(joinPlaces("p3-p4", "p9"), "p3-p9");
  assert.deepEqual([placeName("p3")[0], placeName("header1:p2")[0], placeName("notes3:p1")[1], placeName("slide4")[0]], ["Paragraph 3", "Page header, paragraph 2", "第 3 页幻灯片的备注，第 1 段", "Slide 4"]);
});

test("a slide, its title, its texts and its notes are places", () => {
  const model = textPlaces({ kind: "pptx", truncated: false, changeable: true, slides: [
    { index: 3, title: "Plan", title_place: "slide3:p1", hidden: false, notes: "Say hello", notes_place: "notes3:p1", blocks: [paragraph("Ship", "slide3:p2")] }] });
  assert.deepEqual(model.ids, ["slide3", "slide3:p1", "slide3:p2", "notes3:p1"]);
  assert.equal(model.pick("slide3", "slide3").words, "Plan\nShip");
  assert.equal(model.pick("slide3:p1", "slide3:p2").place, "slide3:p1-p2");
});

test("cells make a rectangle that keeps merged ranges whole", () => {
  const sheet = { name: "Q1 'net'", hidden: false, truncated: false, comments: [], charts: [], merged: [{ row: 1, column: 1, rows: 1, columns: 3 }],
    rows: [{ row: 1, cells: [{ text: "Sales" }] }, { row: 2, cells: [{ text: "1" }, { text: "3", formula: "A2+2" }, null] }, { row: 40, cells: [{ text: "x" }, null, { text: "y" }] }] };
  const model = cellPlaces(sheet);
  assert.deepEqual(model.pick("2:2", "2:2"), { place: "'Q1 ''net'''!B2", words: "3 (=A2+2)", label: ["Cell B2 on “Q1 'net'”", "“Q1 'net'”的单元格 B2"] });
  const wide = model.pick("2:2", "1:1");
  assert.equal(wide.place, "'Q1 ''net'''!A1:C2", "the merged title makes the range wider");
  assert.equal(wide.words, "A1: Sales\nA2: 1\nB2: 3 (=A2+2)");
  assert.equal(model.step("2:1", "ArrowDown"), "40:1", "over the rows that are not drawn");
  assert.equal(model.step("2:2", "ArrowUp"), null, "the merged title covers it");
  assert.equal(model.step("2:3", "ArrowRight"), null);
  assert.equal(copiedCells(model, sheet, "2:1", "40:3"), "1\t3\t\nx\t\ty");
  assert.equal(cellPlaces({ ...sheet, name: "Data", merged: [] }).pick("2:1", "2:1").place, "Data!A2");
  assert.equal(cellPlaces({ ...sheet, name: "Q12", merged: [] }).pick("2:1", "2:1").place, "'Q12'!A2", "a name that reads as a cell is quoted");
});

test("the message names the file, the place and what stands there", () => {
  const at = { place: "p12", label: ["Paragraph 12", "第 12 段"], words: "Sales grew.\nA lot." };
  const message = changeMessage("C:/a/report.docx", at, " Make it shorter ", en);
  assert.match(message, /^Change this place in `C:\/a\/report\.docx`:\n\nMake it shorter\n\nPlace: `p12` \(Paragraph 12\)\nIt says now:\n> Sales grew\.\n> A lot\./);
  assert.match(changeMessage("a.docx", { ...at, selection: "grew" }, "x", en), /These words of it are meant:\n> grew\n/);
  assert.match(changeMessage("a.docx", { ...at, words: "" }, "x", zh), /现在的内容：\n> （空）/);
  assert.ok(changeMessage("a.docx", { ...at, words: "y".repeat(9000) }, "x", en).length < 2000);
  assert.deepEqual(pdfPlace(3, 3, "words", 72.4, 410.6), { place: "page 3, near=(72, 411)", label: ["Page 3", "第 3 页"], words: "words" });
  assert.match(translateMessage("a.pdf", "German", " Umsatz = revenue ", en), /into German with the translate_document tool\.\n\nUse these terms:\nUmsatz = revenue$/);
});

test("only what differs is marked, and what is gone is told", () => {
  const before = docx([paragraph("One"), paragraph("Two"), paragraph("Three"), { type: "table", rows: [["a", "b"], ["c", "d"]] }, paragraph("Last")]);
  const after = docx([paragraph("New"), paragraph("One"), paragraph("Two!"), { type: "table", rows: [["a", "B"], ["c", "d"]] }, paragraph("Last")]);
  const { before: was, removed, count } = documentChanges(before, after);
  assert.deepEqual([...was], [[blockKey("blocks", 0), ""], [blockKey("blocks", 2), "Two"], [blockKey("blocks", 3, 0, 1), "b"]]);
  assert.deepEqual([[...removed], count], [[[blockKey("blocks", 3), ["Three"]]], 4]);
  assert.equal(documentChanges(before, before).count, 0);
  const shorter = documentChanges(before, docx(before.blocks.slice(0, 4)));
  assert.deepEqual([...shorter.removed], [["end:blocks", ["Last"]]]);
});

test("a row that was put in does not mark the rows below it", () => {
  const sheet = (rows) => ({ kind: "xlsx", truncated: false, sheets: [{ name: "S", hidden: false, truncated: false, merged: [], comments: [], charts: [], rows: rows.map((cells, index) => ({ row: index + 1, cells: cells.map((text) => ({ text })) })) }] });
  const { before, count } = documentChanges(sheet([["a", "1"], ["b", "2"], ["c", "3"]]), sheet([["a", "1"], ["n", "9"], ["b", "2"], ["c", "4"]]));
  assert.deepEqual([...before], [[cellKey("S", 2, 1), ""], [cellKey("S", 2, 2), ""], [cellKey("S", 4, 2), "3"]]);
  assert.equal(count, 3);
});

test("slides are compared with the slide they were", () => {
  const slide = (index, title, texts, notes = "") => ({ index, title, hidden: false, notes, blocks: texts.map((text) => paragraph(text)) });
  const deck = (...slides) => ({ kind: "pptx", truncated: false, slides });
  const { before, removed } = documentChanges(deck(slide(1, "A", ["x"]), slide(2, "B", ["y"], "n")), deck(slide(1, "B", ["y", "z"], "n")));
  assert.equal(before.get("slide1#0"), "x", "the last slide left takes the place of the first that is gone");
  assert.deepEqual([...removed.values()], [["B"]]);
});

test("a place that says the same and looks different is found, also after a paragraph was put in above it", () => {
  const p = (text, place) => ({ type: "paragraph", text, place });
  const docx = (looks, ...blocks) => ({ kind: "docx", truncated: false, looks, notes: [], blocks });
  const before = docx({ p1: "a", p2: "b", p3: "c", p4: "d" }, p("One", "p1"), p("Two", "p2"), { type: "table", rows: [["x"]], places: [["p3-p4"]] });
  const after = docx({ p1: "a", p2: "n", p3: "B", p4: "c", p5: "D" }, p("One", "p1"), p("New", "p2"), p("Two", "p3"), { type: "table", rows: [["x"]], places: [["p4-p5"]] });
  const { looks, count } = documentChanges(before, after);
  assert.deepEqual([[...looks], count], [["blocks#2", "blocks#3:0:0"], 1]);
  assert.equal(documentChanges({ ...before, looks: undefined }, after).looks.size, 0);
  const sheet = (looks) => ({ kind: "xlsx", truncated: false, looks, sheets: [{ name: "S", hidden: false, truncated: false, merged: [], comments: [], charts: [], rows: [{ row: 2, cells: [{ text: "a" }, { text: "1" }] }] }] });
  assert.deepEqual([...documentChanges(sheet({ "S!2:1": "a", "S!2:2": "a" }), sheet({ "S!2:1": "a", "S!2:2": "b" })).looks], ["S!2:2"]);
});

test("long documents are compared without a table of all pairs", () => {
  const many = Array.from({ length: 5000 }, (_, index) => `line ${index}`);
  const other = many.map((line) => `${line}!`);
  assert.equal(align(many, other).every((was) => was === -1), true);
  assert.deepEqual([...newLines(["a", "b"], ["a", " ", "c"])], [2]);
});
