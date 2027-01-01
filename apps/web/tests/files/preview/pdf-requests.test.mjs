// Words selected on the pages of a PDF, and the marks of what a change left different.
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { installLoader, STUBS } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

const web = dirname(fileURLToPath(new URL("../../../package.json", import.meta.url)));

installLoader({
  replace: { "/components/files/preview/place-request.tsx": "export const PlaceRequest = (props) => { globalThis.__place = props; return null; };" },
  stubs: { "@/lib/i18n": STUBS.i18n },
});
installDom();
const { createElement: h } = await import("react");
const { PdfRequests, PdfChanges } = await import("../../../components/files/preview/pdf-requests.tsx");
const { PreviewToolbar, useToolbarFits } = await import("../../../components/files/preview/toolbar/preview-toolbar.tsx");
const { setRailTransitioning } = await import("../../../lib/tabs/canvas/rail-motion.ts");
const { setCanvasDragFlag } = await import("../../../lib/tabs/canvas/canvas-motion.ts");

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

test("PdfRequests skips Tab keyup and active rail/canvas motion layout reads", async () => {
  const host = pages(["one"], ["two words"]);
  const span = host.querySelectorAll("span")[1];
  let rectReads = 0;
  Object.assign(host.querySelectorAll(".page")[1], { clientLeft: 0, clientTop: 0 }).getBoundingClientRect = () => {
    rectReads += 1;
    return { left: 10, top: 20 };
  };
  const range = {
    startContainer: span,
    endContainer: span,
    getClientRects: () => { rectReads += 1; return [{ width: 40, left: 110, bottom: 220 }]; },
    getBoundingClientRect: () => { rectReads += 1; return { left: 110, bottom: 220 }; },
  };
  window.getSelection = () => ({ isCollapsed: false, rangeCount: 1, getRangeAt: () => ({ cloneRange: () => range }), toString: () => "two words" });
  const viewer = { annotationEditorMode: 0, getPageView: (index) => ({ viewport: { convertToPdfPoint: (x, y) => [index * 1000 + x, 800 - y] } }) };
  const requests = { typed: { read: () => "", keep() {} }, ask: async () => "" };
  const view = await render(h(PdfRequests, { host: { current: host }, viewer, requests, asking: false }));
  const token = Symbol("pdf-rail");
  try {
    await view.act(async () => {
      const ev = new window.Event("keyup", { bubbles: true });
      ev.key = "Tab";
      host.dispatchEvent(ev);
    });
    assert.equal(rectReads, 0, "Tab keyup inside PDF pane never triggers selection geometry reads");

    setRailTransitioning(token, true);
    await view.act(async () => {
      const ev = new window.Event("keyup", { bubbles: true });
      ev.key = "ArrowRight";
      host.dispatchEvent(ev);
    });
    assert.equal(rectReads, 0, "keyup during active rail motion never triggers selection geometry reads");
    setRailTransitioning(token, false);

    await view.act(async () => {
      const ev = new window.Event("keyup", { bubbles: true });
      ev.key = "ArrowRight";
      host.dispatchEvent(ev);
    });
    assert.ok(rectReads > 0, "normal keyboard selection update still works at rest");
  } finally {
    setRailTransitioning(token, false);
    await view.unmount();
  }
});

test("PreviewToolbar defers ResizeObserver re-renders while rails or canvas panes move and flushes once on settle", async () => {
  const origRO = globalThis.ResizeObserver;
  const origRaf = globalThis.requestAnimationFrame;
  const origCaf = globalThis.cancelAnimationFrame;
  let fireResize = null;
  const rafs = [];
  globalThis.ResizeObserver = class {
    constructor(cb) { fireResize = (width) => cb([{ contentRect: { width } }]); }
    observe() {}
    disconnect() {}
  };
  globalThis.requestAnimationFrame = (fn) => { rafs.push(fn); return rafs.length; };
  globalThis.cancelAnimationFrame = () => {};

  let renders = 0;
  function Probe() {
    renders += 1;
    return h("span", { "data-fits": String(useToolbarFits(600)) });
  }
  const view = await render(h(PreviewToolbar, { label: "PDF controls" }, h(Probe)));
  const token = Symbol("toolbar-rail");
  try {
    await view.act(async () => fireResize(800));
    assert.equal(view.container.querySelector("[data-fits]").getAttribute("data-fits"), "true");
    const rendersAtRest = renders;

    // Simulate 20 frames of sidebar width transition: zero React re-renders mid-flight.
    setRailTransitioning(token, true);
    for (let w = 790; w >= 520; w -= 15) {
      await view.act(async () => fireResize(w));
    }
    assert.equal(renders, rendersAtRest, "PreviewToolbar performs 0 re-renders while railsMoving()");

    // Settle flushes final width once cleanly.
    await view.act(async () => {
      setRailTransitioning(token, false);
      while (rafs.length) rafs.shift()();
    });
    assert.equal(view.container.querySelector("[data-fits]").getAttribute("data-fits"), "false");
    assert.equal(renders, rendersAtRest + 1, "PreviewToolbar commits exactly once after rail motion settles");

    // Same gating for split-pane drag.
    setCanvasDragFlag(true);
    await view.act(async () => fireResize(720));
    assert.equal(renders, rendersAtRest + 1, "PreviewToolbar performs 0 re-renders while canvasPanesMoving()");
    await view.act(async () => {
      setCanvasDragFlag(false);
      while (rafs.length) rafs.shift()();
    });
    assert.equal(view.container.querySelector("[data-fits]").getAttribute("data-fits"), "true");
    assert.equal(renders, rendersAtRest + 2);
  } finally {
    setRailTransitioning(token, false);
    setCanvasDragFlag(false);
    globalThis.ResizeObserver = origRO;
    globalThis.requestAnimationFrame = origRaf;
    globalThis.cancelAnimationFrame = origCaf;
    await view.unmount();
  }
});

test("prepare-document-assets scopes --viewer-container-height and guards no-op TextLayer resets in pdf_viewer.mjs", () => {
  const out = mkdtempSync(join(tmpdir(), "op-pdf-assets-"));
  try {
    execFileSync(process.execPath, [join(web, "scripts/runtime/prepare-document-assets.mjs"), out], { cwd: web, stdio: "pipe" });
    const patched = readFileSync(join(out, "pdfjs/pdf_viewer.mjs"), "utf8");
    assert.doesNotMatch(
      patched,
      /docStyle\.setProperty\("--viewer-container-height"/,
      "pdf_viewer.mjs must never mutate document.documentElement.style on container resize",
    );
    assert.match(
      patched,
      /if \(height > 0 && height !== this\.#previousContainerHeight\)[\s\S]*?this\.container\.style\.setProperty\("--viewer-container-height"/,
      "--viewer-container-height is scoped to this.container and ignores 0px hidden tabs",
    );
    assert.match(
      patched,
      /if \(!selecting && !sized && !misplaced\) \{\s*return;\s*\}/,
      "TextLayer reset skips DOM mutations on keyup/pointerup/blur when not selecting",
    );
    assert.match(
      patched,
      /if \(activeTextLayers\.size === 0\) \{\s*prevRange = undefined;\s*return;\s*\}/,
      "selectionchange skips work when selection does not intersect any PDF textLayer",
    );
  } finally {
    rmSync(out, { recursive: true, force: true });
  }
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
