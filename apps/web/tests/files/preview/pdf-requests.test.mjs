// Words selected on the pages of a PDF, and the marks of what a change left different.
import assert from "node:assert/strict";
import { test } from "node:test";
import { installLoader, STUBS } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

installLoader({
  replace: { "/components/files/preview/place-request.tsx": "export const PlaceRequest = (props) => { globalThis.__place = props; return null; };" },
  stubs: { "@/lib/i18n": STUBS.i18n },
});
installDom();
const { createElement: h } = await import("react");
const { PdfRequests, PdfChanges } = await import("../../../components/files/preview/pdf-requests.tsx");

const settle = (view) => view.act(async () => { for (let i = 0; i < 6; i++) await new Promise((resolve) => setTimeout(resolve, 2)); });

/** The pages as pdf.js draws them: a text layer with a span for each text. */
function pages(...texts) {
  const host = document.createElement("div");
  host.innerHTML = texts.map((page, index) => `<div class="page" data-page-number="${index + 1}"><div class="textLayer">${page.map((text) => `<span>${text}</span>`).join("")}</div></div>`).join("");
  document.body.appendChild(host);
  return host;
}
const pdf = (...texts) => ({ numPages: texts.length, getPage: async (page) => ({ getTextContent: async () => ({ items: texts[page - 1].map((str) => ({ str })) }) }) });

test("a selection names its page, its words and where it begins, and an annotation tool takes none", async () => {
  const host = pages(["one"], ["two words"]);
  const span = host.querySelectorAll("span")[1];
  Object.assign(host.querySelectorAll(".page")[1], { clientLeft: 0, clientTop: 0 }).getBoundingClientRect = () => ({ left: 10, top: 20 });
  const range = { startContainer: span, endContainer: span, getClientRects: () => [{ width: 40, left: 110, bottom: 220 }], getBoundingClientRect: () => ({ left: 110, bottom: 220 }) };
  window.getSelection = () => ({ isCollapsed: false, rangeCount: 1, getRangeAt: () => ({ cloneRange: () => range }), toString: () => "two words" });
  const viewer = { annotationEditorMode: 0, getPageView: (index) => ({ viewport: { convertToPdfPoint: (x, y) => [index * 1000 + x, 800 - y] } }) };
  const requests = { typed: { read: () => "", keep() {} }, ask: async () => "" };
  const view = await render(h(PdfRequests, { host: { current: host }, viewer, requests, asking: true }));
  assert.match(view.container.textContent, /Select the words on the page/);
  const select = () => view.act(async () => { for (const type of ["pointerdown", "pointerup"]) span.dispatchEvent(new window.Event(type, { bubbles: true })); });
  await select();
  assert.deepEqual([globalThis.__place.at.place, globalThis.__place.at.words, globalThis.__place.at.label[0]], ["page 2, near=(1100, 600)", "two words", "Page 2"]);
  assert.equal(view.container.textContent, "", "the hint is gone once something is selected");
  viewer.annotationEditorMode = 9;
  await select();
  assert.equal(globalThis.__place.at, null, "words selected to be highlighted are not asked about");
  await view.unmount();
});

test("the texts a page did not have before are marked, also on a page that is drawn later", async () => {
  const host = pages(["same"], ["old and new", "kept"]);
  const listeners = [];
  const bus = { on: (_name, listener) => listeners.push(listener) };
  const shown = [];
  let closed = 0;
  const before = new Blob(["x"]);
  const view = await render(h(PdfChanges, { pdf: pdf(["same"], ["old and new", "kept"], ["added"], []), bus, host: { current: host }, before, onGo: (page) => shown.push(page),
    open: () => ({ promise: Promise.resolve(pdf(["same"], ["old", "kept"], [], ["gone"])), destroy: async () => { closed++; } }) }));
  await settle(view);
  const marked = () => [...document.querySelectorAll("span.changed")].map((span) => span.textContent);
  assert.deepEqual(marked(), ["old and new"]);
  assert.deepEqual([...view.container.querySelectorAll("button")].map((item) => item.textContent), ["2", "3", "4"], "a page that lost words differs too");
  assert.deepEqual(shown, [2], "the first change is shown");
  const late = document.createElement("div");
  late.dataset.pageNumber = "3";
  late.innerHTML = '<div class="textLayer"><span>added</span></div>';
  document.body.appendChild(late);
  await view.act(async () => { for (const listener of listeners) listener({ source: { div: late } }); });
  assert.deepEqual(marked(), ["old and new", "added"]);
  await view.unmount();
  assert.deepEqual([marked(), closed], [[], 1]);
});
