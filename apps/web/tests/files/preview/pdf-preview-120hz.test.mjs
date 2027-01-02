// Regression tests for Track F2 & Wave 2 Track O4 PDF 120Hz Smoothness:
// 1. Parallel cached pdf.mjs + pdf_viewer.mjs import & single hoisted pdf_viewer.css in document.head
// 2. Direct bytes.arrayBuffer() zero-copy open + HTTP Range streaming (disableAutoFetch: true, rangeChunkSize: 65536)
// 3. maxCanvasPixels <= 8M, enableDetailCanvas: false, per-page CSS containment + viewport will-change: scroll-position
// 4. Single shared IntersectionObserver across all sidebar page thumbnails
// 5. GPU-composited instant zoom preview + single debounced PDF.js settle commit & Ctrl+wheel zoom
// 6. Active wheel-scroll deferral (__opIsScrolling / __opWhenScrollIdle) + immediate pointerdown / Find flush
// 7. prepare-document-assets.mjs patches: detached TextLayer.#getCtx canvas, zero-layout DrawLayer.#hasSelection,
//    lazy O(N) TextAccessibilityManager sort, and PDFPageView.draw mid-scroll secondary-layer deferral
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { registerHooks } from "node:module";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { afterEach, test } from "node:test";
import { fileURLToPath } from "node:url";
import { installLoader, STUBS } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

const web = dirname(fileURLToPath(new URL("../../../package.json", import.meta.url)));

globalThis.__pdfCoreLoads = 0;
globalThis.__pdfViewerLoads = 0;
globalThis.__pdfEvalOrder = [];
globalThis.__pdfDocumentCalls = [];
globalThis.__pdfViewerOptions = [];
globalThis.__pdfScaleWrites = [];
globalThis.__readPreviewBytesCalls = 0;

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/lib/documents/read-preview-bytes": "export const readPreviewBytes = async (...args) => { globalThis.__readPreviewBytesCalls++; return new Uint8Array([37, 80, 68, 70]); };",
    "@/lib/documents/pdf-editor": "export const bindPdfEditor = () => ({ destroy() {} });",
  },
  replace: {
    "/components/files/preview/pdf-requests.tsx": "export const PdfChanges = () => null; export const PdfRequests = () => null;",
    "/components/files/preview/toolbar/preview-toolbar.tsx": [
      "import { createElement as h } from 'react';",
      "export const PreviewToolbar = ({ children }) => h('div', { role: 'toolbar' }, children);",
      "export const ToolbarButton = ({ label, onClick }) => h('button', { type: 'button', 'aria-label': label, onClick }, label);",
      "export const ToolbarChoice = () => null;",
      "export const ToolbarSeparator = () => null;",
      "export const ToolbarSpacer = () => null;",
      "export const PageStepper = () => null;",
      "export const ZoomMenu = ({ percent, disabled, onStep, onPick }) => h('div', { 'data-zoom-menu': '' },",
      "  h('span', { 'data-zoom-percent': '' }, `${percent}%`),",
      "  h('button', { type: 'button', 'aria-label': 'Zoom out', disabled, onClick: () => onStep(-1) }, '-'),",
      "  h('button', { type: 'button', 'aria-label': 'Zoom in', disabled, onClick: () => onStep(1) }, '+'),",
      "  h('button', { type: 'button', 'aria-label': 'Fit width', disabled, onClick: () => onPick('page-width') }, 'Fit width'),",
      ");",
      "export const SearchToggle = ({ open, onToggle }) => h('button', { type: 'button', 'aria-label': 'Find in PDF', 'aria-pressed': open, onClick: onToggle }, 'Find');",
      "export const MoreMenu = () => null;",
      "export const FindBar = () => null;",
      "export const useToolbarFits = () => true;",
    ].join("\n"),
  },
});

registerHooks({
  resolve(specifier, context, next) {
    if (specifier === "/document-assets/pdfjs/pdf.mjs") {
      return {
        url: "data:text/javascript," + encodeURIComponent(`
          globalThis.__pdfCoreLoads++;
          globalThis.__pdfEvalOrder.push("core");
          globalThis.pdfjsLib = { ready: true };
          export const GlobalWorkerOptions = { workerSrc: "" };
          export const AnnotationEditorType = { NONE: 0, DISABLE: -1 };
          export const AnnotationMode = { ENABLE: 1 };
          export function getDocument(params) {
            globalThis.__pdfDocumentCalls.push(params);
            const pdf = {
              numPages: globalThis.__pdfNumPages ?? 25,
              getOutline: async () => [],
              getPage: async () => ({
                getViewport: () => ({ width: 100, height: 140 }),
                render: () => ({ promise: Promise.resolve(), cancel() {} }),
              }),
            };
            return { promise: Promise.resolve(pdf), destroy: async () => {} };
          }
        `),
        shortCircuit: true,
      };
    }
    if (specifier === "/document-assets/pdfjs/pdf_viewer.mjs") {
      return {
        url: "data:text/javascript," + encodeURIComponent(`
          if (!globalThis.pdfjsLib?.ready) throw new ReferenceError("pdfjsLib must evaluate before pdf_viewer.mjs");
          globalThis.__pdfViewerLoads++;
          globalThis.__pdfEvalOrder.push("viewer");
          export class EventBus {
            constructor() { this.handlers = new Map(); }
            on(name, fn) { (this.handlers.get(name) ?? this.handlers.set(name, []).get(name)).push(fn); }
            dispatch(name, payload) { for (const fn of this.handlers.get(name) ?? []) fn(payload); }
          }
          export class PDFLinkService {
            setViewer() {}
            setDocument() {}
          }
          export class PDFFindController {}
          export class PDFViewer {
            constructor(options) {
              this.options = options;
              this._scaleValue = "auto";
              this._scale = 1;
              this.currentPageNumber = 1;
              globalThis.__pdfViewerOptions.push(options);
            }
            get currentScale() { return this._scale; }
            get currentScaleValue() { return this._scaleValue; }
            set currentScaleValue(v) {
              this._scaleValue = String(v);
              const numeric = Number(v);
              if (Number.isFinite(numeric) && numeric > 0) this._scale = numeric;
              else if (v === "page-width") this._scale = 1;
              globalThis.__pdfScaleWrites.push(String(v));
              this.options.eventBus.dispatch("scalechanging", { scale: this._scale });
            }
            setDocument(pdf) {
              if (pdf) this.options.eventBus.dispatch("pagesinit", {});
            }
          }
        `),
        shortCircuit: true,
      };
    }
    return next(specifier, context);
  },
});

installDom();

const { createElement: h } = await import("react");
const { PdfPreview, ensurePdfViewerCss } = await import("../../../components/files/preview/pdf-preview.tsx");

const settle = (ms = 20) => new Promise((resolve) => setTimeout(resolve, ms));
const wheelEvent = (init = {}) => Object.assign(new window.Event("wheel", { bubbles: true, cancelable: true }), { deltaY: 0, ctrlKey: false, metaKey: false, ...init });

afterEach(() => {
  globalThis.__pdfDocumentCalls = [];
  globalThis.__pdfViewerOptions = [];
  globalThis.__pdfScaleWrites = [];
  globalThis.__readPreviewBytesCalls = 0;
  document.body.innerHTML = "";
  document.head.querySelectorAll('link[data-pdf-viewer-css="true"]').forEach((node) => node.remove());
});

test("PdfPreview streams HTTP URLs via Range requests, opens direct Blob bytes without readPreviewBytes, hoists CSS once, and keeps detail canvas disabled", async () => {
  // 1. HTTP URL -> direct Range streaming with zero readPreviewBytes copy!
  const httpView = await render(h(PdfPreview, { sourceUrl: "/files/raw?project_id=p1&path=paper.pdf", path: "paper.pdf" }));
  await httpView.act(() => settle(25));

  assert.equal(globalThis.__readPreviewBytesCalls, 0, "HTTP URL must NOT buffer the whole PDF via readPreviewBytes");
  assert.equal(globalThis.__pdfDocumentCalls.length, 1);
  assert.equal(globalThis.__pdfDocumentCalls[0].url, "/files/raw?project_id=p1&path=paper.pdf");
  assert.equal(globalThis.__pdfDocumentCalls[0].withCredentials, true);
  assert.equal(globalThis.__pdfDocumentCalls[0].disableAutoFetch, true);
  assert.equal(globalThis.__pdfDocumentCalls[0].rangeChunkSize, 65536);

  // Viewer options: capped canvas pixels + detail canvas kept disabled (pdfjs-dist@6.3.289 scroll/zoom raster regression guard).
  assert.equal(globalThis.__pdfViewerOptions[0].maxCanvasPixels, 6_291_456);
  assert.equal(globalThis.__pdfViewerOptions[0].enableDetailCanvas, false);

  // Stylesheet hoisted once globally in document.head, zero duplicate <link> inside the reader.
  assert.equal(httpView.container.querySelectorAll("link[rel=stylesheet]").length, 0, "no per-tab <link> inside PdfPreview");
  assert.equal(document.head.querySelectorAll('link[data-pdf-viewer-css="true"]').length, 1);
  ensurePdfViewerCss();
  assert.equal(document.head.querySelectorAll('link[data-pdf-viewer-css="true"]').length, 1, "ensurePdfViewerCss is idempotent");

  // 2. Direct Blob prop -> bytes.arrayBuffer() with zero readPreviewBytes and cached library imports!
  const blobView = await render(h(PdfPreview, {
    bytes: new Blob(["%PDF-1.7"]),
    sourceUrl: "blob:local-pdf",
    path: "draft.pdf",
  }));
  await blobView.act(() => settle(25));

  assert.equal(globalThis.__readPreviewBytesCalls, 0, "direct Blob bytes bypass fetch(blob:) / readPreviewBytes double-copy");
  assert.equal(globalThis.__pdfDocumentCalls.length, 2);
  assert.ok(globalThis.__pdfDocumentCalls[1].data instanceof Uint8Array);
  assert.equal(globalThis.__pdfCoreLoads, 1, "pdf.mjs imported once and cached");
  assert.equal(globalThis.__pdfViewerLoads, 1, "pdf_viewer.mjs imported once and cached");
  assert.deepEqual(globalThis.__pdfEvalOrder, ["core", "viewer"], "pdf.mjs evaluates strictly before pdf_viewer.mjs (globalThis.pdfjsLib)");
  assert.ok(document.head.querySelector('link[rel="modulepreload"][href="/document-assets/pdfjs/pdf_viewer.mjs"]'), "pdf_viewer.mjs is modulepreloaded in parallel");
  assert.equal(document.head.querySelectorAll('link[data-pdf-viewer-css="true"]').length, 1, "second PDF tab still shares 1 head stylesheet");

  await httpView.unmount();
  await blobView.unmount();
});

test("PdfPreview sidebar uses ONE shared IntersectionObserver for all 25 thumbnails", async () => {
  const origIO = globalThis.IntersectionObserver;
  let observerCount = 0;
  let observedCount = 0;
  let disconnectedCount = 0;
  globalThis.IntersectionObserver = class {
    constructor(cb, options) {
      observerCount++;
      this.cb = cb;
      this.options = options;
    }
    observe() { observedCount++; }
    unobserve() {}
    disconnect() { disconnectedCount++; }
  };
  try {
    globalThis.__pdfNumPages = 25;
    const view = await render(h(PdfPreview, { sourceUrl: "/files/raw?project_id=p1&path=book.pdf", path: "book.pdf" }));
    await view.act(() => settle(25));

    const toggle = view.container.querySelector('button[aria-label="Pages and outline"]');
    assert.ok(toggle);
    await view.act(async () => {
      toggle.click();
      await settle(25);
    });

    assert.equal(view.container.querySelectorAll("aside canvas").length, 25);
    assert.equal(observerCount, 1, "25 thumbnails must share exactly ONE IntersectionObserver");
    assert.equal(observedCount, 25);

    await view.unmount();
    assert.equal(disconnectedCount, 1, "shared observer disconnects cleanly on unmount");
  } finally {
    globalThis.IntersectionObserver = origIO;
    delete globalThis.__pdfNumPages;
  }
});

test("pdf-preview.module.css isolates per-page layout, style containment, and viewport scroll-position promotion", () => {
  const css = readFileSync(join(web, "components/files/preview/pdf-preview.module.css"), "utf8");
  assert.match(css, /\.viewport\s*\{[^}]*contain:\s*layout style paint;/);
  assert.match(css, /\.viewport\s*\{[^}]*will-change:\s*scroll-position;/);
  assert.match(css, /\.viewport\s+:global\(\.pdfViewer\s+\.page\)\s*\{[^}]*contain:\s*layout style;/);
  const surface = readFileSync(join(web, "components/files/surfaces/pdf-surface.tsx"), "utf8");
  assert.match(surface, /useState\(\(\)\s*=>\s*bytes\)/, "PdfSurface freezes openingBytes across autosave draft updates");
});

test("PdfPreview animates rapid zoom steps on the GPU and commits one crisp PDF.js settle re-rasterization", async () => {
  const view = await render(h(PdfPreview, { sourceUrl: "/files/raw?project_id=p1&path=paper.pdf", path: "paper.pdf" }));
  await view.act(() => settle(25));

  // Initial pagesinit writes "page-width" once.
  assert.deepEqual(globalThis.__pdfScaleWrites, ["page-width"]);
  globalThis.__pdfScaleWrites = [];

  const zoomIn = view.container.querySelector('button[aria-label="Zoom in"]');
  const fitWidth = view.container.querySelector('button[aria-label="Fit width"]');
  const percent = view.container.querySelector("[data-zoom-percent]");
  const pagesEl = view.container.querySelector(".pdfViewer");
  const viewport = view.container.querySelector("[data-pdf-viewport]");
  assert.ok(zoomIn && fitWidth && percent && pagesEl && viewport);

  // 4 rapid clicks -> immediate GPU transform scale + label update, ZERO PDF.js scale writes!
  for (let i = 0; i < 4; i++) {
    await view.act(async () => {
      zoomIn.click();
      await settle(10);
    });
  }
  assert.equal(percent.textContent, "200%");
  assert.equal(pagesEl.style.transform, "scale(2)");
  assert.equal(pagesEl.style.willChange, "transform");
  assert.equal(globalThis.__pdfScaleWrites.length, 0, "rapid zoom steps must not re-rasterize PDF.js mid-gesture");

  // After settle delay (180ms), GPU preview clears and exactly ONE crisp PDF.js commit lands.
  await view.act(() => settle(230));
  assert.equal(pagesEl.style.transform, "");
  assert.equal(pagesEl.style.willChange, "");
  assert.deepEqual(globalThis.__pdfScaleWrites, ["2"]);

  // Ctrl+wheel routes through the same GPU preview + debounced commit path.
  globalThis.__pdfScaleWrites = [];
  await view.act(async () => {
    viewport.dispatchEvent(wheelEvent({ deltaY: -100, ctrlKey: true }));
    await settle(10);
  });
  assert.match(pagesEl.style.transform, /^scale\(/);
  assert.equal(globalThis.__pdfScaleWrites.length, 0);

  // Symbolic preset ("page-width") cancels any pending numeric debounce and commits cleanly on next frame.
  await view.act(async () => {
    fitWidth.click();
    await settle(40);
  });
  assert.equal(pagesEl.style.transform, "");
  assert.deepEqual(globalThis.__pdfScaleWrites, ["page-width"]);

  // Ensure the cancelled numeric debounce never fires late.
  await view.act(() => settle(220));
  assert.deepEqual(globalThis.__pdfScaleWrites, ["page-width"]);

  await view.unmount();
});

test("PdfPreview defers secondary page layer work during active wheel scroll and flushes immediately on pointerdown or Find", async () => {
  const view = await render(h(PdfPreview, { sourceUrl: "/files/raw?project_id=p1&path=paper.pdf", path: "paper.pdf" }));
  await view.act(() => settle(25));

  const viewport = view.container.querySelector("[data-pdf-viewport]");
  const findBtn = view.container.querySelector('button[aria-label="Find in PDF"]');
  assert.ok(viewport && findBtn);
  assert.equal(viewport.__opIsScrolling(), false);

  // Non-zoom wheel activates scroll deferral; callbacks queue instead of running mid-scroll.
  const ran = [];
  viewport.dispatchEvent(wheelEvent({ deltaY: 120 }));
  assert.equal(viewport.__opIsScrolling(), true);
  viewport.__opWhenScrollIdle(() => ran.push("page-1"));
  viewport.__opWhenScrollIdle(() => ran.push("page-2"));
  assert.deepEqual(ran, [], "secondary layers stay deferred while wheel scrolling is active");

  // Pointerdown flushes deferred layers synchronously so text selection works without waiting.
  viewport.dispatchEvent(new window.Event("pointerdown"));
  assert.equal(viewport.__opIsScrolling(), false);
  assert.deepEqual(ran, ["page-1", "page-2"]);

  // Opening Find also flushes deferred layers immediately and disables mid-scroll deferral while Find is open.
  ran.length = 0;
  viewport.dispatchEvent(wheelEvent({ deltaY: 120 }));
  assert.equal(viewport.__opIsScrolling(), true);
  viewport.__opWhenScrollIdle(() => ran.push("page-3"));
  assert.deepEqual(ran, []);
  await view.act(async () => {
    findBtn.click();
    await settle(10);
  });
  assert.deepEqual(ran, ["page-3"]);
  assert.equal(viewport.__opIsScrolling(), false);

  // Close Find, scroll again, and confirm idle timer drains deferred callbacks automatically.
  await view.act(async () => {
    findBtn.click();
    await settle(10);
  });
  ran.length = 0;
  viewport.dispatchEvent(wheelEvent({ deltaY: 120 }));
  viewport.__opWhenScrollIdle(() => ran.push("page-4"));
  viewport.__opWhenScrollIdle(() => ran.push("page-5"));
  assert.deepEqual(ran, []);
  await view.act(() => settle(190));
  assert.equal(viewport.__opIsScrolling(), false);
  assert.deepEqual(ran, ["page-4", "page-5"]);

  await view.unmount();
  assert.equal(viewport.__opIsScrolling, undefined, "viewport scroll hooks cleaned up on unmount");
});

test("prepare-document-assets patches pdf.mjs and pdf_viewer.mjs hot spots without regressions", async () => {
  const out = mkdtempSync(join(tmpdir(), "op-pdf-a11y-"));
  try {
    execFileSync(process.execPath, [join(web, "scripts/runtime/prepare-document-assets.mjs"), out], { cwd: web, stdio: "pipe" });
    const patchedCore = readFileSync(join(out, "pdfjs/pdf.mjs"), "utf8");
    const patched = readFileSync(join(out, "pdfjs/pdf_viewer.mjs"), "utf8");

    // 1. TextLayer.#getCtx must keep its measurement canvas detached from document.body.
    const getCtxStart = patchedCore.indexOf("static #getCtx(");
    const getCtxEnd = patchedCore.indexOf("\n  }", getCtxStart);
    assert.ok(getCtxStart > 0 && getCtxEnd > getCtxStart, "TextLayer.#getCtx located in patched pdf.mjs");
    assert.equal(
      patchedCore.slice(getCtxStart, getCtxEnd).includes("document.body.append("),
      false,
      "TextLayer.#getCtx must not append its measurement canvas to document.body",
    );

    // 2. DrawLayer.#hasSelection tracks passive selectionchange state so idle scroll makes ZERO getSelection() calls.
    const hasSelStart = patchedCore.indexOf("static #hasSelection()");
    const hasSelEnd = patchedCore.indexOf("\n  }", hasSelStart) + 4;
    assert.ok(hasSelStart > 0 && hasSelEnd > hasSelStart, "DrawLayer.#hasSelection located in patched pdf.mjs");
    const hasSelMethod = patchedCore.slice(hasSelStart, hasSelEnd);
    assert.match(patchedCore, /static #hasActiveSelection = false;/);
    assert.match(patchedCore, /this\.#hasActiveSelection = false;\n\s+for \(const root of this\.#selections\)/);
    assert.match(patchedCore, /this\.#hasActiveSelection = true;\n\s+const rotators = new WeakMap\(\);/);
    assert.match(patchedCore, /DrawLayer\.#hasActiveSelection = false;/);

    const DrawLayerProbe = new Function("doc", `
      class Probe {
        static #hasActiveSelection = false;
        static #isSelecting = false;
        ${hasSelMethod.replace("document.getSelection()", "doc.getSelection()")}
        static setState(active, selecting) { Probe.#hasActiveSelection = active; Probe.#isSelecting = selecting; }
        static check() { return Probe.#hasSelection(); }
      }
      return Probe;
    `);

    let getSelectionCalls = 0;
    let collapsed = true;
    const probe = DrawLayerProbe({
      getSelection: () => {
        getSelectionCalls++;
        return { isCollapsed: collapsed };
      },
    });

    // Idle (no active selection and not dragging): returns false with ZERO getSelection() calls!
    probe.setState(false, false);
    assert.equal(probe.check(), false);
    assert.equal(getSelectionCalls, 0, "idle scroll must not call document.getSelection() (avoids Blink UpdateStyleAndLayout)");

    // Active non-collapsed selection reported by selectionchange: checks selection and returns true.
    collapsed = false;
    probe.setState(true, false);
    assert.equal(probe.check(), true);
    assert.equal(getSelectionCalls, 1);

    // Active pointer drag selection (#isSelecting): checks selection even before selectionchange fires.
    probe.setState(false, true);
    assert.equal(probe.check(), true);
    assert.equal(getSelectionCalls, 2);

    // 3. TextLayerBuilder pins --scale-factor/--total-scale-factor and scales via CSS `scale` without TextLayer.update().
    assert.match(patched, /syncScale\(viewport\)\s*\{/);
    assert.match(patched, /this\.div\.style\.setProperty\("--scale-factor", String\(viewport\.scale\)\)/);
    assert.match(patched, /this\.div\.style\.setProperty\("--total-scale-factor", String\(viewport\.scale \* \(viewport\.userUnit \|\| 1\)\)\)/);
    assert.match(patched, /this\.div\.style\.scale = Math\.abs\(ratio - 1\) < 1e-4 \? "" : String\(ratio\)/);
    assert.match(patched, /this\.textLayer\?\.syncScale\?\.\(this\.viewport\)/);

    const tlbStart = patched.indexOf("class TextLayerBuilder {");
    const tlbEnd = patched.indexOf("  #bindMouse(", tlbStart);
    assert.ok(tlbStart > 0 && tlbEnd > tlbStart, "TextLayerBuilder methods located in patched pdf_viewer.mjs");
    let tlUpdateCalls = 0;
    let tlRenderCalls = 0;
    const MockTextLayer = class {
      constructor() { this.textDivs = []; this.textContentItemsStr = []; }
      async render() { tlRenderCalls++; }
      update() { tlUpdateCalls++; }
      cancel() {}
    };
    const TextLayerBuilder = new Function("TextLayer", `${patched.slice(tlbStart, tlbEnd)}\n  #bindMouse() {}\n  static #removeGlobalSelectionListener() {}\n}\nreturn TextLayerBuilder;`)(MockTextLayer);
    const tlb = new TextLayerBuilder({ pdfPage: { streamTextContent: () => ({}) } });
    // Initial render at scale 2.0, rotation 0 -> pins custom props & clears CSS scale.
    await tlb.render({ viewport: { scale: 2, rotation: 0, userUnit: 1 } });
    assert.equal(tlRenderCalls, 1);
    assert.equal(tlUpdateCalls, 0);
    assert.equal(tlb.div.style.getPropertyValue("--scale-factor"), "2");
    assert.equal(tlb.div.style.getPropertyValue("--total-scale-factor"), "2");
    assert.equal(tlb.div.style.scale, "");
    // Scale-only zoom to 3.0 -> syncScale updates CSS `scale` to "1.5" with ZERO TextLayer.update() calls!
    assert.equal(tlb.syncScale({ scale: 3, rotation: 0, userUnit: 1 }), true);
    assert.equal(tlb.div.style.scale, "1.5");
    await tlb.render({ viewport: { scale: 3, rotation: 0, userUnit: 1 } });
    assert.equal(tlUpdateCalls, 0, "scale-only zoom must skip O(N) TextLayer.update() loop");
    assert.equal(tlb.div.style.scale, "1.5");
    // Rotation change (90 deg) -> re-pins base scale/rotation and falls back to TextLayer.update().
    assert.equal(tlb.syncScale({ scale: 3, rotation: 90, userUnit: 1 }), false);
    await tlb.render({ viewport: { scale: 3, rotation: 90, userUnit: 1 } });
    assert.equal(tlUpdateCalls, 1, "rotation change falls back to TextLayer.update()");
    assert.equal(tlb.div.style.getPropertyValue("--scale-factor"), "3");
    assert.equal(tlb.div.style.scale, "");

    // 4. PDFViewer.#setScaleUpdatePages reads #refreshLocation() BEFORE mutating --scale-factor.
    const setScaleIdx = patched.indexOf("#setScaleUpdatePages(");
    const setScaleSlice = patched.slice(setScaleIdx, setScaleIdx + 900);
    const refreshLocPos = setScaleSlice.indexOf("this.#refreshLocation();");
    const setPropPos = setScaleSlice.indexOf('this.viewer.style.setProperty("--scale-factor"');
    assert.ok(refreshLocPos > 0 && setPropPos > refreshLocPos, "#refreshLocation() must run before setting --scale-factor");

    // 5. PDFPageView.draw defers secondary layers during active wheel scroll with stale-canvas guard.
    assert.match(patched, /scrollHost\?\.__opIsScrolling\?\.\(\)/);
    assert.match(patched, /scrollHost\.__opWhenScrollIdle\(/);
    assert.match(patched, /this\.canvas !== canvas \|\| !canvasWrapper\.isConnected/);

    // 6. TextAccessibilityManager lazy + single-pass O(N) rect-cached sorting + rAF waiting flush.
    const start = patched.indexOf("class TextAccessibilityManager {");
    const end = patched.indexOf(";// ./web/text_highlighter.js", start);
    assert.ok(start > 0 && end > start, "TextAccessibilityManager class located in patched pdf_viewer.mjs");
    const classSource = patched.slice(start, end);

    const binarySearchFirstItem = (items, condition) => {
      let min = 0;
      let max = items.length - 1;
      if (max < 0 || !condition(items[max])) return items.length;
      while (min < max) {
        const mid = (min + max) >> 1;
        if (condition(items[mid])) max = mid;
        else min = mid + 1;
      }
      return min;
    };
    const TextAccessibilityManager = new Function("binarySearchFirstItem", `${classSource}\nreturn TextAccessibilityManager;`)(binarySearchFirstItem);

    // Build 100 synthetic text spans in reversed visual order and count getBoundingClientRect() calls.
    let rectReads = 0;
    const spans = Array.from({ length: 100 }, (_, i) => {
      const attrs = new Map();
      return {
        order: 100 - i,
        parentNode: null,
        getBoundingClientRect() {
          rectReads++;
          return { x: 10, y: (100 - i) * 20, width: 80, height: 14 };
        },
        getAttribute: (k) => attrs.get(k) ?? null,
        setAttribute: (k, v) => attrs.set(k, v),
        removeAttribute: (k) => attrs.delete(k),
      };
    });

    const mgr = new TextAccessibilityManager();
    mgr.setTextMapping(spans);
    mgr.enable();
    assert.equal(rectReads, 0, "enable() on a page without annotations performs ZERO getBoundingClientRect() calls");

    // Pre-queued waiting annotations also defer sorting until rAF (0 sync rect reads inside enable()).
    const rafQueue = [];
    const origRaf = globalThis.requestAnimationFrame;
    globalThis.requestAnimationFrame = (cb) => { rafQueue.push(cb); return rafQueue.length; };
    try {
      const mgr2 = new TextAccessibilityManager();
      mgr2.setTextMapping(spans);
      const queuedAnnot = { id: "annot-queued", getBoundingClientRect: () => ({ x: 10, y: 305, width: 40, height: 14 }) };
      mgr2.addPointerInTextLayer(queuedAnnot, false);
      mgr2.enable();
      assert.equal(rectReads, 0, "enable() with queued annotations defers rect reads to rAF (0 sync forced layout)");
      assert.equal(rafQueue.length, 1);
      rafQueue.shift()();
      assert.ok(rectReads >= 100 && rectReads <= 130, `rAF flush runs single-pass O(N) + O(log N) sort, got ${rectReads}`);
      mgr2.disable();
    } finally {
      globalThis.requestAnimationFrame = origRaf;
    }

    // Explicit addPointerInTextLayer after enable() runs single-pass O(N) + O(log N) immediately.
    rectReads = 0;
    const annotation = {
      id: "annot-1",
      getBoundingClientRect: () => ({ x: 10, y: 505, width: 40, height: 14 }),
    };
    mgr.addPointerInTextLayer(annotation, false);
    assert.ok(rectReads >= 100 && rectReads <= 130, `expected single-pass O(N) + O(log N) rect reads, got ${rectReads}`);

    // Second annotation reuses the cached sorted order without re-sorting N spans!
    const beforeSecond = rectReads;
    const annotation2 = {
      id: "annot-2",
      getBoundingClientRect: () => ({ x: 10, y: 805, width: 40, height: 14 }),
    };
    mgr.addPointerInTextLayer(annotation2, false);
    assert.ok(rectReads - beforeSecond <= 15, `second pointer lookup should be O(log N), got ${rectReads - beforeSecond}`);
  } finally {
    rmSync(out, { recursive: true, force: true });
  }
});
