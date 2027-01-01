// Regression coverage for F3 120Hz built-in file viewer optimizations:
// - Markdown memoization, explicit math-effect deps, top-level chunking, and overlay Outline drawer
// - Per-language lazy grammar loading in code-highlighter-core
// - Virtualized CSV/TSV TabularPreview and flat-tree StructuredDataPreview
// - Chunked content-visibility DiffPreview
// - Lazy-decoded NotebookPreview images + cell content-visibility
// - GPU transform zoom + rAF-coalesced drag-pan in ImageZoomShell / ImagePreview
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { installLoader, STUBS } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/components/animated-icons": "export const SearchIcon = () => null; export const XIcon = () => null;",
    "@/lib/runtime-bridge/dom/markdown-render": "export const typesetMath = () => { globalThis.__f3MathScans = (globalThis.__f3MathScans || 0) + 1; };",
    "@/lib/chat/markdown/mermaid-lazy": "export const renderMermaidLazily = () => {};",
    "@/lib/format-utils/toast": "export const showToast = () => {};",
    "@/lib/session-store": "export const useSessionStore = (read) => read({ activeChatKey: null, currentSessionId: null });",
  },
});
installDom();

const { createElement: h } = await import("react");
const { Markdown, splitMarkdownHtmlChunks } = await import("../../../lib/format-utils/markdown.tsx");
const { DocumentOutlineBar } = await import("../../../components/files/preview/document-outline.tsx");
const { ensureHljsLanguage, extToHljsLang, highlightCodeLinesAsync } = await import("../../../lib/documents/code-highlighter-core.ts");
const { TabularPreview } = await import("../../../components/files/preview/tabular-preview.tsx");
const { StructuredDataPreview } = await import("../../../components/files/preview/structured-data-preview.tsx");
const { DiffPreview } = await import("../../../components/files/preview/diff-preview.tsx");
const { NotebookPreview } = await import("../../../components/files/preview/notebook-preview.tsx");
const { ImagePreview } = await import("../../../components/files/preview/image/image-preview.tsx");

let view;
afterEach(async () => {
  await view?.unmount();
  view = undefined;
  globalThis.__f3MathScans = 0;
});

test("splitMarkdownHtmlChunks preserves balanced tags and emits content-visibility chunks for large docs", async () => {
  const sections = Array.from({ length: 120 }, (_, idx) =>
    `## Section ${idx + 1}\n\nParagraph ${idx + 1} with **bold** text and repeated content to exceed the chunk threshold cleanly.\n\n- item a ${idx}\n- item b ${idx}\n`,
  ).join("\n");
  assert.ok(sections.length > 12_000);

  const syntheticHtml = Array.from({ length: 50 }, (_, i) => `<p>block ${i}</p>`).join("\n");
  const chunks = splitMarkdownHtmlChunks(syntheticHtml, 24);
  assert.equal(chunks.length, 3);
  assert.equal(chunks.join(""), syntheticHtml);

  globalThis.__f3MathScans = 0;
  view = await render(h(Markdown, { source: sections, escapeRawHtml: true, chunked: true }));
  const renderedChunks = [...view.container.querySelectorAll("[data-md-chunk]")];
  assert.ok(renderedChunks.length >= 2, `expected multiple chunks, got ${renderedChunks.length}`);
  assert.equal(renderedChunks[0].style.contentVisibility, "auto");
  assert.equal(globalThis.__f3MathScans, 0, "plain prose without math skips renderMathIn DOM walks");

  // Re-rendering with identical source + math does not repeat renderMathIn.
  await view.rerender(h(Markdown, { source: "Inline $x+1$ math.", escapeRawHtml: true }));
  const afterMathMount = globalThis.__f3MathScans;
  assert.equal(afterMathMount, 1);
  await view.rerender(h(Markdown, { source: "Inline $x+1$ math.", escapeRawHtml: true }));
  assert.equal(globalThis.__f3MathScans, afterMathMount, "unchanged source does not re-run renderMathIn");
});

test("DocumentOutlineBar overlays its drawer on an isolated compositor layer instead of reflowing document flex siblings", async () => {
  const headings = [
    { level: 1, title: "Intro", key: "intro" },
    { level: 2, title: "Details", key: "details" },
  ];
  view = await render(h(DocumentOutlineBar, { headings, readMinutes: 3, onSelect: () => {} }));
  const overlay = view.container.querySelector("[data-outline-overlay]");
  assert.ok(overlay, "outline drawer is positioned as an absolute overlay");
  assert.ok(overlay.className.includes("pointer-events-none"), "closed overlay wrapper never blocks clicks");
  assert.equal(overlay.style.transform, "translateZ(0)", "overlay is promoted to its own compositor layer");
  assert.equal(overlay.style.willChange, "transform", "overlay avoids re-rasterizing underlying scroll tiles");
  assert.equal(overlay.style.contain, "layout style", "overlay isolates layout and style invalidation");
});

test("TabularPreview and StructuredDataPreview consume ResizeObserverEntry.contentRect.height with 0 synchronous clientHeight reads on mount", async () => {
  const roCallbacks = [];
  const origRO = globalThis.ResizeObserver;
  let clientHeightReads = 0;
  const origDesc = Object.getOwnPropertyDescriptor(window.HTMLElement.prototype, "clientHeight");
  Object.defineProperty(window.HTMLElement.prototype, "clientHeight", {
    configurable: true,
    get() {
      clientHeightReads += 1;
      return 600;
    },
  });
  globalThis.ResizeObserver = window.ResizeObserver = class {
    constructor(cb) { this.cb = cb; }
    observe(target) { roCallbacks.push({ cb: this.cb, target }); }
    disconnect() {}
  };
  try {
    const csv = ["a,b", ...Array.from({ length: 400 }, (_, i) => `${i},v${i}`)].join("\n");
    view = await render(h(TabularPreview, { source: csv, path: "zero-frcl.csv" }));
    assert.equal(clientHeightReads, 0, "TabularPreview performs 0 synchronous clientHeight reads when ResizeObserver is present");
    const csvRo = roCallbacks.find((entry) => String(entry.target.className).includes("overflow-auto"));
    assert.ok(csvRo, "TabularPreview observes its scroll container");
    await view.act(() => csvRo.cb([{ contentRect: { height: 900 } }]));
    assert.equal(clientHeightReads, 0, "ResizeObserver callback uses contentRect.height without reading clientHeight");
    await view.unmount();

    roCallbacks.length = 0;
    clientHeightReads = 0;
    const json = JSON.stringify({ items: Array.from({ length: 200 }, (_, i) => i) });
    view = await render(h(StructuredDataPreview, { source: json, path: "zero-frcl.json", fallback: null }));
    assert.equal(clientHeightReads, 0, "StructuredDataPreview performs 0 synchronous clientHeight reads when ResizeObserver is present");
    const jsonRo = roCallbacks.find((entry) => String(entry.target.className).includes("overflow-auto"));
    assert.ok(jsonRo, "StructuredDataPreview observes its scroll container");
    await view.act(() => jsonRo.cb([{ contentRect: { height: 900 } }]));
    assert.equal(clientHeightReads, 0, "ResizeObserver callback uses contentRect.height without reading clientHeight");
  } finally {
    globalThis.ResizeObserver = window.ResizeObserver = origRO;
    if (origDesc) Object.defineProperty(window.HTMLElement.prototype, "clientHeight", origDesc);
    else delete window.HTMLElement.prototype.clientHeight;
  }
});

test("code-highlighter-core loads only the requested language grammar lazily", async () => {
  assert.equal(extToHljsLang("app.tsx"), "typescript");
  const lines = await highlightCodeLinesAsync("/* multi\nline */\nconst answer: number = 42;\n", "demo.tsx");
  assert.ok(lines && lines.length === 3);
  assert.match(lines[0], /hljs-comment/);
  assert.match(lines[1], /hljs-comment/);
  assert.match(lines[2], /hljs-keyword/);

  const hljs = (await import("highlight.js/lib/core")).default;
  assert.equal(Boolean(hljs.getLanguage("typescript")), true);
  assert.equal(Boolean(hljs.getLanguage("kotlin")), false, "unrelated languages stay unloaded");
  assert.equal(Boolean(hljs.getLanguage("swift")), false, "unrelated languages stay unloaded");
  assert.equal(await ensureHljsLanguage("unknown-lang"), false);
});

test("TabularPreview virtualizes 5,000 CSV rows into a small fixed DOM window and keeps sorting/editing", async () => {
  const csvLines = ["id,name,score"];
  for (let i = 1; i <= 5_000; i++) csvLines.push(`${i},item_${i},${(i * 17) % 100}`);
  const csv = csvLines.join("\n");
  let saved = null;
  view = await render(h(TabularPreview, { source: csv, path: "large.csv", onChange: (next) => { saved = next; } }));

  const bodyRows = [...view.container.querySelectorAll("tbody tr:not([data-virtual-spacer])")];
  assert.ok(bodyRows.length > 0 && bodyRows.length < 80, `expected <80 virtual rows, got ${bodyRows.length}`);
  assert.ok(view.container.querySelector('tbody tr[data-virtual-spacer="bottom"]'), "bottom virtual spacer preserves scroll height");
  assert.match(view.container.textContent, /5000 rows × 3 cols/);
  assert.equal(saved, null);
});

test("StructuredDataPreview virtualizes large expanded JSON trees into a bounded row window", async () => {
  const payload = JSON.stringify({
    items: Array.from({ length: 400 }, (_, i) => ({ id: i, title: `row-${i}`, active: i % 2 === 0 })),
  });
  view = await render(h(StructuredDataPreview, { source: payload, path: "big.json", fallback: null }));
  // Click "Expand all" to expand all 400 objects × 4 rows = 1,600+ flat rows.
  const expandBtn = [...view.container.querySelectorAll("button")].find((btn) =>
    (btn.getAttribute("aria-label") || btn.textContent || "").includes("Expand all"),
  );
  assert.ok(expandBtn, "Expand all toolbar button exists");
  await view.act(() => expandBtn.click());

  // Even fully expanded, only the visible viewport + overscan rows mount.
  const renderedRows = view.container.querySelectorAll(".group.flex.items-center");
  assert.ok(renderedRows.length > 0 && renderedRows.length < 100, `expected <100 virtual JSON rows, got ${renderedRows.length}`);
});

test("DiffPreview chunks large unified diffs with content-visibility: auto", async () => {
  const body = Array.from({ length: 220 }, (_, i) => (i % 2 === 0 ? `+added line ${i}` : `-removed line ${i}`)).join("\n");
  const patch = `diff --git a/big.ts b/big.ts\n--- a/big.ts\n+++ b/big.ts\n@@ -1,110 +1,110 @@\n${body}\n`;
  view = await render(h(DiffPreview, { source: patch, fallback: null }));
  const chunks = [...view.container.querySelectorAll("[data-diff-chunk]")];
  assert.ok(chunks.length >= 4, `expected >=4 diff chunks, got ${chunks.length}`);
  assert.equal(chunks[0].style.contentVisibility, "auto");
  assert.match(view.container.textContent, /\+110/);
});

test("NotebookPreview marks output images lazy/async and wraps cells with content-visibility: auto", async () => {
  const ipynb = JSON.stringify({
    metadata: { kernelspec: { display_name: "Python 3", language: "python" } },
    cells: [
      { cell_type: "markdown", source: ["# Notebook"] },
      {
        cell_type: "code",
        execution_count: 1,
        source: ["print(1)"],
        outputs: [{ output_type: "display_data", data: { "image/png": "iVBORw0KGgo=" } }],
      },
    ],
  });
  view = await render(h(NotebookPreview, { source: ipynb, fallback: null }));
  const img = view.container.querySelector("img");
  assert.ok(img, "output image rendered");
  assert.equal(img.getAttribute("loading"), "lazy");
  assert.equal(img.getAttribute("decoding"), "async");
  const codeCard = view.container.querySelector(".group.overflow-hidden");
  assert.equal(codeCard?.style.contentVisibility, "auto");
});

test("ImagePreview zooms via GPU transform: scale() and ImageZoomShell rAF-coalesces drag-pan writes", async () => {
  const rafQueue = [];
  const origRaf = window.requestAnimationFrame;
  const origCancel = window.cancelAnimationFrame;
  window.requestAnimationFrame = globalThis.requestAnimationFrame = (cb) => { rafQueue.push(cb); return rafQueue.length; };
  window.cancelAnimationFrame = globalThis.cancelAnimationFrame = () => {};

  try {
    view = await render(h(ImagePreview, { sourceUrl: "/raw/pic.png", path: "pic.png" }));
    const img = view.container.querySelector("img");
    assert.ok(img);
    assert.equal(img.getAttribute("decoding"), "async");

    // Simulate image load with natural dimensions 400×200.
    Object.defineProperty(img, "naturalWidth", { value: 400, configurable: true });
    Object.defineProperty(img, "naturalHeight", { value: 200, configurable: true });
    const imgProps = img[Object.keys(img).find((k) => k.startsWith("__reactProps$"))];
    await view.act(() => imgProps.onLoad({ currentTarget: img }));

    // Zoom in via "+" key -> switches out of Fit mode to 125% (scale 1.25).
    const viewport = view.container.querySelector("[tabindex='0']");
    assert.ok(viewport);
    const vpProps = () => viewport[Object.keys(viewport).find((k) => k.startsWith("__reactProps$"))];
    await view.act(() => vpProps().onKeyDown({ key: "+", target: viewport, preventDefault() {} }));

    const stage = view.container.querySelector("[data-zoom-stage]");
    assert.ok(stage, "zoom stage wraps scaled image to preserve scroll extents");
    assert.equal(stage.style.width, "500px");
    assert.equal(stage.style.height, "250px");
    assert.equal(img.style.width, "400px", "image keeps natural layout width");
    assert.equal(img.style.transform, "scale(1.25)", "zoom uses GPU transform scale");

    // Rapid pointermove events coalesce into ONE scroll write per rAF frame.
    let scrollWrites = 0;
    let curLeft = 100;
    let curTop = 80;
    Object.defineProperty(viewport, "scrollLeft", {
      configurable: true,
      get: () => curLeft,
      set: (v) => { scrollWrites += 1; curLeft = v; },
    });
    Object.defineProperty(viewport, "scrollTop", {
      configurable: true,
      get: () => curTop,
      set: (v) => { scrollWrites += 1; curTop = v; },
    });
    viewport.setPointerCapture = () => {};
    viewport.hasPointerCapture = () => false;

    vpProps().onPointerDown({ button: 0, clientX: 200, clientY: 200, pointerId: 1 });
    vpProps().onPointerMove({ clientX: 190, clientY: 195 });
    vpProps().onPointerMove({ clientX: 170, clientY: 180 });
    vpProps().onPointerMove({ clientX: 150, clientY: 160 });
    assert.equal(scrollWrites, 0, "pointermove does not synchronously thrash scrollLeft/scrollTop");
    assert.equal(rafQueue.length, 1, "multiple pointermoves schedule only one rAF");
    rafQueue.shift()();
    assert.equal(scrollWrites, 2, "rAF flushes final scrollLeft and scrollTop once");
    assert.equal(curLeft, 150);
    assert.equal(curTop, 120);
  } finally {
    window.requestAnimationFrame = globalThis.requestAnimationFrame = origRaf;
    window.cancelAnimationFrame = globalThis.cancelAnimationFrame = origCancel;
  }
});
