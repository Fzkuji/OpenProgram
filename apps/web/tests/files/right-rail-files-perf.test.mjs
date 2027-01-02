// WP-R2 regression tests: Right Sidebar Files tab 120Hz+/240Hz+ drag & toggle.
// Verifies:
//   1. Zero per-pixel JS custom-property writes into <file-tree-container> Shadow DOM.
//   2. Pure CSS @container + fluid column alignment matches computeFileColumnLayout at 0px drift.
//   3. Width-only horizontal drag triggers 0 rangeMoved() rAFs & 0 onRowsRendered calls.
//   4. Vertical resize, redraw.resume(), and FolderSizeSubscription bursts defer during viewportMoving()
//      and flush cleanly on onViewportMotionSettle().
//   5. FileBreadcrumb ResizeObserver defers applyFit() during viewportMoving() and snaps on settle.
//   6. #104 animation preservation & containment on Files panel scrollers.
import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";
import React, { act, createElement as h } from "react";
import { createRoot } from "react-dom/client";
import { parseHTML } from "linkedom";

const require = createRequire(import.meta.url);
const webRoot = fileURLToPath(new URL("../../", import.meta.url));
const read = (rel) => readFileSync(join(webRoot, rel), "utf8");

const bundle = await build({
  stdin: {
    contents: [
      'export * from "./components/files/explorer/file-column-layout";',
      'export * from "./components/files/explorer/pierre-tree-theme";',
      'export * from "./components/files/explorer/pierre-file-tree";',
      'export * from "./components/files/tree/file-tree-columns";',
      'export * from "./components/files/file-management";',
      'export * from "./lib/tabs/canvas/rail-motion";',
    ].join("\n"),
    resolveDir: webRoot,
    loader: "tsx",
  },
  bundle: true,
  write: false,
  format: "cjs",
  platform: "node",
  jsx: "automatic",
  loader: { ".css": "empty" },
  plugins: [{
    name: "host",
    setup(b) {
      b.onLoad({ filter: /\.css$/ }, () => ({ contents: "export default new Proxy({}, { get: (_t, k) => String(k) });", loader: "js" }));
      b.onResolve({ filter: /^react(?:-dom)?(?:\/.*)?$/ }, ({ path }) => ({ path: require.resolve(path), external: true }));
      b.onResolve({ filter: /^@\/lib\/i18n$/ }, () => ({ path: "i18n", namespace: "fake" }));
      b.onResolve({ filter: /^@\/lib\/net\/ws\/ws-request$/ }, () => ({ path: "ws", namespace: "fake" }));
      b.onLoad({ filter: /.*/, namespace: "fake" }, ({ path }) => ({
        contents: path === "i18n"
          ? 'export const useTranslation = () => ({ text: (en) => en, locale: "en" }); export const translateText = (en) => en;'
          : 'export const wsRequest = (action, payload) => globalThis.__filesPerfQuery?.(action, payload) ?? Promise.resolve(null);',
        loader: "js",
      }));
    },
  }],
});

const tempDir = mkdtempSync(join(tmpdir(), "op-files-perf-"));
let api;
try {
  const out = join(tempDir, "bundle.cjs");
  writeFileSync(out, bundle.outputFiles[0].text);
  api = require(out);
} finally {
  rmSync(tempDir, { recursive: true, force: true });
}

function setupDom() {
  const parsed = parseHTML('<html><body><div id="root"></div></body></html>');
  const browserGlobals = [
    "window", "document", "Event", "HTMLDivElement", "ShadowRoot", "HTMLElement",
    "HTMLStyleElement", "Element", "HTMLTemplateElement", "SVGElement",
    "HTMLInputElement", "Node", "MutationObserver", "customElements",
    "ResizeObserver", "IntersectionObserver", "requestAnimationFrame", "cancelAnimationFrame",
    "IS_REACT_ACT_ENVIRONMENT",
  ];
  const saved = Object.fromEntries(browserGlobals.map((k) => [k, globalThis[k]]));
  globalThis.window = parsed.window;
  globalThis.document = parsed.document;
  for (const key of browserGlobals) {
    if (key !== "window" && key !== "document") {
      globalThis[key] = parsed.window[key];
    }
  }
  const observers = [];
  class ManualResizeObserver {
    constructor(callback) {
      this.callback = callback;
      this.targets = new Set();
      observers.push(this);
    }
    observe(target) { this.targets.add(target); }
    unobserve(target) { this.targets.delete(target); }
    disconnect() { this.targets.clear(); }
  }
  globalThis.ResizeObserver = ManualResizeObserver;
  globalThis.IntersectionObserver = class { observe() {} disconnect() {} };
  globalThis.requestAnimationFrame = (cb) => setTimeout(cb, 0);
  globalThis.cancelAnimationFrame = clearTimeout;
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  Object.defineProperties(parsed.window.HTMLElement.prototype, {
    scrollTop: { configurable: true, writable: true, value: 0 },
    clientHeight: { configurable: true, get: () => 600 },
    clientWidth: { configurable: true, get: () => 300 },
  });
  parsed.window.HTMLElement.prototype.scrollTo = function (opts) { this.scrollTop = opts?.top ?? this.scrollTop; };
  parsed.window.Element.prototype.getClientRects ??= function () { return this.isConnected ? [{}] : []; };

  const triggerResize = (target, width, height) => {
    for (const obs of observers) {
      if (obs.targets.has(target)) {
        obs.callback([{ target, contentRect: { width, height } }], obs);
      }
    }
  };
  const flushFrames = async (rounds = 4) => {
    for (let i = 0; i < rounds; i++) {
      await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
    }
  };
  const root = createRoot(parsed.document.getElementById("root"));
  return {
    parsed,
    root,
    observers,
    triggerResize,
    flushFrames,
    async cleanup() {
      await act(async () => { root.unmount(); });
      Object.assign(globalThis, saved);
      delete globalThis.__filesPerfQuery;
    },
  };
}

test("pure CSS @container column alignment matches computeFileColumnLayout at 0px drift across all widths", () => {
  const { computeFileColumnLayout, fileColumnWidths, FILE_ALL_COLUMNS_MIN_WIDTH, pierreTreeCSS } = api;
  const css = read("components/files/files-panel.module.css");

  // Both shadow-DOM tree and light-DOM header share the exact same 720px threshold & clamp(72px, 100cqi - 138px, 100px).
  assert.match(pierreTreeCSS, /\[data-file-tree-virtualized-root="true"\][^}]*container-type:\s*inline-size;\s*container-name:\s*op-files-tree;/);
  assert.match(pierreTreeCSS, /@container op-files-tree \(min-width: 720px\)/);
  assert.match(pierreTreeCSS, /clamp\(72px,\s*calc\(100cqi - 138px\),\s*100px\)/);
  assert.match(pierreTreeCSS, /\[data-file-tree-virtualized-scroll="true"\][^}]*contain:\s*layout style;/);

  assert.match(css, /\.cols\s*\{[^}]*container:\s*op-files-cols \/ inline-size;/);
  assert.match(css, /@container op-files-cols \(min-width: 720px\)/);
  assert.match(css, /clamp\(72px,\s*calc\(100cqi - 138px\),\s*100px\)/);
  assert.match(css, /\.treeCol\s*\{[^}]*contain:\s*layout style;/);

  // Verify the exact pixel math of CSS formulas vs computeFileColumnLayout across narrow, medium, threshold, and wide widths.
  const clamp = (min, val, max) => Math.max(min, Math.min(max, val));
  for (const W of [200, 224, 232, 240, 260, 420, 719, 720, 760, 960, 1280]) {
    const layout = computeFileColumnLayout(W, false);
    const all = W >= FILE_ALL_COLUMNS_MIN_WIDTH;
    assert.equal(layout.all, all, `W=${W}: breakpoint mismatch`);
    const cssSizeCol = all ? 100 : clamp(72, W - 138, 100);
    assert.equal(cssSizeCol, layout.sizeWidth, `W=${W}: Size column width must match to 0px`);

    // Header inner grid width = (W - 12) - 6 = W - 18.
    const headerRowOuter = W - 12;
    const headerInner = headerRowOuter - fileColumnWidths.padding;
    const cssDecorationWidth = all ? 440 : cssSizeCol;
    assert.equal(cssDecorationWidth, layout.metaWidth - fileColumnWidths.padding, `W=${W}: decoration width matches metaWidth - padding`);

    // Right edge of Size / Kind in header and in shadow-DOM row both sit at W - 12 (6px margin + 6px right padding).
    const headerNameTrack = Math.max(all ? 120 : 48, headerInner - cssDecorationWidth);
    assert.equal(headerNameTrack, layout.nameWidth, `W=${W}: Name column width matches to 0px`);
    assert.equal(
      fileColumnWidths.inset + headerNameTrack,
      W - fileColumnWidths.inset - fileColumnWidths.padding - cssDecorationWidth,
      `W=${W}: header Name/Size divider aligns 1:1 with shadow-DOM decoration start`,
    );
  }
});

test("static source contracts: zero per-pixel CSS var writes, stable onRowsRendered, viewportMoving gates, #104 transitions preserved", () => {
  const pierre = read("components/files/explorer/pierre-file-tree.tsx");
  const fileTree = read("components/files/tree/file-tree.tsx");
  const fileMgmt = read("components/files/file-management.tsx");
  const css = read("components/files/files-panel.module.css");

  // 0 per-pixel CSS custom-property writes or header width mutations in PierreFileTree.
  assert.doesNotMatch(pierre, /--op-files-name-width|--op-files-size-width|--op-files-meta-width|--op-files-more-columns|--op-files-meta-columns|--op-files-size-start|--op-files-size-end/);
  assert.doesNotMatch(pierre, /columns\.style\.width/);
  assert.doesNotMatch(pierre, /useEffect\(\(\) => \{\s*onRowsRendered\?\./);

  // viewportMoving() + onViewportMotionSettle() wired in all three WP-R2 files.
  assert.match(pierre, /viewportMoving\(/);
  assert.match(pierre, /onViewportMotionSettle\(/);
  assert.match(fileTree, /viewportMoving\(/);
  assert.match(fileTree, /onViewportMotionSettle\(/);
  assert.match(fileMgmt, /viewportMoving\(/);
  assert.match(fileMgmt, /onViewportMotionSettle\(/);

  const fileDetails = read("components/files/file-details.tsx");
  assert.match(fileDetails, /<HoverTip label=\{text\("Close", "关闭"\)\}>/);
  assert.doesNotMatch(fileDetails, /<Button[^>]*\btitle=/);

  // #104: .treeToolbar & .treeSearchPanel animation timings remain unchanged.
  assert.match(css, /\.treeToolbar\s*\{[^}]*transition:\s*height var\(--motion-medium\) var\(--ease-standard\);/);
  assert.match(css, /\.treeSearchPanel\s*\{[^}]*transition:\s*height var\(--motion-medium\) var\(--ease-standard\),\s*margin-top var\(--motion-medium\) var\(--ease-standard\),\s*opacity var\(--motion-fast\) var\(--ease-standard\),\s*transform var\(--motion-medium\) var\(--ease-standard\);/);
});

test("PierreFileTree: horizontal drag triggers 0 CSS var writes and 0 rangeMoved/onRowsRendered calls; vertical resize defers until settle", async () => {
  const env = setupDom();
  const entries = Array.from({ length: 30 }, (_, i) => ({ path: `file-${i}.ts`, type: "file", size: 100 + i, mtime: 1000 }));
  const renderedCalls = [];
  const noop = () => {};
  try {
    await act(async () => {
      env.root.render(h(api.PierreFileTree, {
        projectId: "drag-test",
        entries,
        expanded: new Set(),
        selected: null,
        onExpandedChange: noop,
        onSelect: noop,
        onRowsRendered: (paths) => renderedCalls.push(paths.size),
      }));
    });
    await env.flushFrames();

    const hostEl = env.parsed.document.getElementById("root").firstElementChild;
    const scrollEl = env.parsed.document.querySelector("file-tree-container").shadowRoot
      .querySelector("[data-file-tree-virtualized-scroll]");
    assert.ok(hostEl && scrollEl, "mounted PierreFileTree host and shadow scroll element");

    const setPropCalls = [];
    const origSetProperty = hostEl.style.setProperty.bind(hostEl.style);
    hostEl.style.setProperty = (...args) => {
      setPropCalls.push(args);
      return origSetProperty(...args);
    };

    const initialRenderCount = renderedCalls.length;
    const dragToken = Symbol("drag");
    api.setRailSizing(dragToken, true);

    // Simulate 25 horizontal drag pixels (260 -> 740px) with constant height 600px.
    for (let w = 260; w <= 740; w += 20) {
      await act(async () => {
        env.triggerResize(hostEl, w, 600);
        env.triggerResize(scrollEl, w, 600);
      });
    }
    await env.flushFrames();

    assert.equal(setPropCalls.length, 0, "0 CSS custom-property writes on host during horizontal drag");
    assert.equal(renderedCalls.length, initialRenderCount, "width-only drag triggers 0 rangeMoved / onRowsRendered calls");

    // Vertical height change during active motion defers until settle.
    await act(async () => { env.triggerResize(scrollEl, 740, 360); });
    await env.flushFrames();
    assert.equal(renderedCalls.length, initialRenderCount, "vertical resize during viewportMoving() defers rangeMoved()");

    api.setRailSizing(dragToken, false);
    await env.flushFrames();
    assert.equal(renderedCalls.length, initialRenderCount + 1, "deferred vertical resize flushes once on settle");
  } finally {
    await env.cleanup();
  }
});

test("PierreFileTree: Frame-0 open during rail transition defers FolderSizeSubscription burst until settle", async () => {
  const env = setupDom();
  const entries = [
    { path: "src", type: "dir", size: 0, mtime: 1000 },
    { path: "docs", type: "dir", size: 0, mtime: 1000 },
  ];
  const sizeCalls = [];
  globalThis.__filesPerfQuery = async (action, payload) => {
    if (action === "project_folder_size") {
      sizeCalls.push(payload.path);
      return { state: "complete", bytes: 4096, complete: true };
    }
    return null;
  };
  const noop = () => {};
  const renderTree = (active) => h(api.PierreFileTree, {
    projectId: "defer-sizes-test",
    active,
    entries,
    expanded: new Set(),
    selected: null,
    onExpandedChange: noop,
    onSelect: noop,
  });
  const token = Symbol("open-transition");
  try {
    // Mount collapsed/inactive first, populate visibleFolders via initial scroll connect.
    await act(async () => { env.root.render(renderTree(false)); });
    await env.flushFrames();
    assert.deepEqual(sizeCalls, [], "inactive tree starts 0 folder size queries");

    // Open right sidebar on Frame 0 (setRailTransitioning(true) active).
    api.setRailTransitioning(token, true);
    await act(async () => { env.root.render(renderTree(true)); });
    await env.flushFrames();
    assert.deepEqual(sizeCalls, [], "Frame-0 open during rail transition defers FolderSizeSubscription mounts");

    // Transition settles -> folder size subscriptions mount cleanly post-paint.
    api.setRailTransitioning(token, false);
    await env.flushFrames();
    assert.deepEqual(sizeCalls.sort(), ["docs", "src"], "folder size subscriptions run cleanly once motion settles");
  } finally {
    api.setRailTransitioning(token, false);
    await env.cleanup();
  }
});

test("FileBreadcrumb: ResizeObserver gates applyFit during viewportMoving() and snaps once on settle", async () => {
  const env = setupDom();
  const widths = { alex: 30, Desktop: 70, EasyEdit: 65, easyeditor: 60, evaluate: 60 };
  let rectReads = 0;
  const proto = env.parsed.window.HTMLElement.prototype;
  const oldRect = proto.getBoundingClientRect;
  proto.getBoundingClientRect = function () {
    rectReads += 1;
    return { width: widths[this.textContent] ?? 0 };
  };
  const visible = () => [...env.parsed.document.querySelectorAll("nav button")]
    .map((btn) => (btn.dataset.path === undefined ? "…" : btn.textContent));
  const dragToken = Symbol("breadcrumb-drag");
  try {
    await act(async () => {
      env.root.render(h(api.FileBreadcrumb, {
        root: "alex",
        path: "Desktop/EasyEdit/easyeditor/evaluate",
        onLocate: () => {},
      }));
    });
    const navEl = env.parsed.document.querySelector('nav[aria-label="File path"]');
    assert.ok(navEl);
    await act(async () => { env.triggerResize(navEl, 400, 32); });
    await env.flushFrames();
    assert.deepEqual(visible(), ["alex", "Desktop", "EasyEdit", "easyeditor", "evaluate"]);

    const readsBeforeDrag = rectReads;
    api.setRailSizing(dragToken, true);
    for (let w = 390; w >= 250; w -= 10) {
      await act(async () => { env.triggerResize(navEl, w, 32); });
    }
    await env.flushFrames();
    assert.equal(rectReads, readsBeforeDrag, "0 getBoundingClientRect calls during drag");
    assert.deepEqual(
      visible(),
      ["alex", "Desktop", "EasyEdit", "easyeditor", "evaluate"],
      "no breadcrumb truncation React re-renders while dragging",
    );

    // Release drag -> breadcrumb snaps cleanly to final 250px width on settle.
    api.setRailSizing(dragToken, false);
    await env.flushFrames();
    assert.deepEqual(visible(), ["alex", "…", "easyeditor", "evaluate"], "snaps cleanly to final width after settle");
  } finally {
    api.setRailSizing(dragToken, false);
    proto.getBoundingClientRect = oldRect;
    await env.cleanup();
  }
});
