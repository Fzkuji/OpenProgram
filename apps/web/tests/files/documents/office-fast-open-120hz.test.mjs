// Regression tests for Track F2 Office Fast-Open:
// 1. Deferred open-time bound.save() fidelity check (0ms Frame-1 block while preserving 100% data-loss safety)
// 2. Host availability prefetch & immutable module caching
// 3. Instant <OfficeContent> opening overlay (without .officeLoading) + clean background iframe hibernation LRU
// 4. ETag-friendly GET caching and content-visibility: auto chunking in OfficeFallbackPreview
import assert from "node:assert/strict";
import { deflateRawSync } from "node:zlib";
import { registerHooks } from "node:module";
import { afterEach, test } from "node:test";
import { installLoader, STUBS } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

const MODULE_HASH = "c".repeat(64);
const MODULE_URL = `/api/documents/office-module/${MODULE_HASH}.js`;
globalThis.__officeModuleLoads = 0;

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/components/ui/button": "export const buttonVariants = () => ''; export const Button = 'button';",
    "@/components/ui/badge": "export const Badge = ({ children }) => children;",
    "@/components/ui/spinner": "export const Spinner = () => null;",
    "@/lib/nav/use-app-router": "export const useAppRouter = () => ({ push() {} });",
  },
});

registerHooks({
  resolve(specifier, context, next) {
    if (specifier === MODULE_URL) {
      return {
        url: "data:text/javascript," + encodeURIComponent(`
          globalThis.__officeModuleLoads++;
          export const mountOfficeEditor = (...args) => globalThis.__officeFixture.mount(...args);
        `),
        shortCircuit: true,
      };
    }
    return next(specifier, context);
  },
});

installDom();

const { createElement: h } = await import("react");
const {
  createBoundOfficeEditor,
  invalidateOfficeHostCache,
  officeHostAvailability,
  prefetchOfficeHost,
} = await import("../../../lib/documents/office-editor.ts");
const { OfficeSurface } = await import("../../../components/files/surfaces/office-surface.tsx");
const { OfficeFallbackPreview } = await import("../../../components/files/preview/office-fallback-preview.tsx");

function zip(parts) {
  const chunks = [];
  const directory = [];
  let offset = 0;
  for (const [name, text] of Object.entries(parts)) {
    const raw = Buffer.from(text);
    const data = deflateRawSync(raw);
    const file = Buffer.from(name);
    const local = Buffer.alloc(30);
    local.writeUInt32LE(0x04034b50, 0);
    local.writeUInt16LE(8, 8);
    local.writeUInt32LE(data.length, 18);
    local.writeUInt32LE(raw.length, 22);
    local.writeUInt16LE(file.length, 26);
    const central = Buffer.alloc(46);
    central.writeUInt32LE(0x02014b50, 0);
    central.writeUInt16LE(8, 10);
    central.writeUInt32LE(data.length, 20);
    central.writeUInt32LE(raw.length, 24);
    central.writeUInt16LE(file.length, 28);
    central.writeUInt32LE(offset, 42);
    chunks.push(local, file, data);
    directory.push(central, file);
    offset += local.length + file.length + data.length;
  }
  const size = directory.reduce((sum, b) => sum + b.length, 0);
  const end = Buffer.alloc(22);
  end.writeUInt32LE(0x06054b50, 0);
  end.writeUInt16LE(directory.length / 2, 8);
  end.writeUInt16LE(directory.length / 2, 10);
  end.writeUInt32LE(size, 12);
  end.writeUInt32LE(offset, 16);
  return new Blob([...chunks, ...directory, end]);
}

const deck = (slides) => zip({
  "[Content_Types].xml": "<Types/>",
  "ppt/presentation.xml": `<p:presentation xmlns:p="p"><p:sldIdLst>${'<p:sldId id="1" r:id="r"/>'.repeat(slides)}</p:sldIdLst></p:presentation>`,
});

const settle = (ms = 10) => new Promise((resolve) => setTimeout(resolve, ms));

afterEach(() => {
  invalidateOfficeHostCache();
  delete globalThis.__officeFixture;
  document.body.innerHTML = "";
});

test("deferred fidelity check resolves Frame 1 without blocking on bound.save(), and catches incomplete reads asynchronously", async () => {
  const exportedIncomplete = await deck(2).arrayBuffer();
  const calls = { saves: 0, staged: 0, destroyed: 0, errors: [] };
  let mountOptions;
  globalThis.__officeFixture = {
    mount(_container, options) {
      mountOptions = options;
      const instance = {
        getState: () => ({ status: "ready", readonly: false, dirty: false, destroyed: calls.destroyed > 0 }),
        setReadonly() {},
        flushPendingSaves: async () => {},
        destroy: async () => { calls.destroyed++; },
        save: async () => {
          calls.saves++;
          const file = new File([exportedIncomplete], "talk.pptx");
          await options.onSave(file);
          return file;
        },
      };
      return { activate: async () => instance, destroy: instance.destroy };
    },
  };
  const controller = {
    getState: () => ({ editorRevision: 0 }),
    attachRichEditor: () => () => {},
    stageRichExport: async () => { calls.staged++; },
    markRichEditorDirty() {},
  };

  let resolveError;
  const errorSeen = new Promise((resolve) => { resolveError = resolve; });
  const editor = await createBoundOfficeEditor({
    container: document.createElement("div"),
    controller,
    bytes: deck(10),
    fileName: "talk.pptx",
    hostUrl: "http://host-deferred.office.localhost:18100/office-host.html",
    moduleUrl: MODULE_URL,
    initialMode: "edit",
    deferFidelityCheck: true,
    fidelityProbeDelayMs: 10,
    onError: (error) => { calls.errors.push(error); resolveError(); },
  });
  assert.ok(editor);
  assert.equal(calls.saves, 0, "open resolves immediately without blocking on bound.save()");
  assert.equal(calls.destroyed, 0);

  await errorSeen;
  await settle(10);
  assert.equal(calls.saves, 1, "background fidelity probe runs after paint");
  assert.equal(calls.staged, 0, "probe export is never staged as a draft");
  assert.equal(calls.destroyed, 1, "incomplete read destroys editor automatically");
  assert.equal(calls.errors.length, 1);
  assert.equal(calls.errors[0].name, "IncompleteReadError");
  assert.deepEqual(calls.errors[0].read, { expected: 10, kept: 2 });
  assert.ok(mountOptions);
});

test("deferred fidelity check gates early onSave before stageRichExport so an incomplete read can never overwrite disk", async () => {
  const exportedIncomplete = await deck(1).arrayBuffer();
  const calls = { saves: 0, staged: 0, destroyed: 0, errors: [] };
  let mountOptions;
  globalThis.__officeFixture = {
    mount(_container, options) {
      mountOptions = options;
      const instance = {
        getState: () => ({ status: "ready", readonly: false, dirty: false, destroyed: calls.destroyed > 0 }),
        setReadonly() {},
        flushPendingSaves: async () => {},
        destroy: async () => { calls.destroyed++; },
        save: async () => { calls.saves++; return new File([exportedIncomplete], "talk.pptx"); },
      };
      return { activate: async () => instance, destroy: instance.destroy };
    },
  };
  const controller = {
    getState: () => ({ editorRevision: 0 }),
    attachRichEditor: () => () => {},
    stageRichExport: async () => { calls.staged++; },
    markRichEditorDirty() {},
  };

  await createBoundOfficeEditor({
    container: document.createElement("div"),
    controller,
    bytes: deck(8),
    fileName: "talk.pptx",
    hostUrl: "http://host-gate.office.localhost:18100/office-host.html",
    moduleUrl: MODULE_URL,
    initialMode: "edit",
    deferFidelityCheck: true,
    fidelityProbeDelayMs: 5000,
    onError: (error) => calls.errors.push(error),
  });

  // User attempts to save BEFORE the idle timer fires: onSave still verifies completeness.
  await assert.rejects(
    mountOptions.onSave(new File([exportedIncomplete], "talk.pptx")),
    (error) => error.name === "IncompleteReadError" && error.read.expected === 8 && error.read.kept === 1,
  );
  assert.equal(calls.staged, 0, "stageRichExport must never run on an incomplete read");
  assert.equal(calls.destroyed, 1);
  assert.equal(calls.saves, 0, "idle probe was cancelled");
});

test("prefetchOfficeHost deduplicates availability fetch, propagates 503 to first open, and caches immutable module", async () => {
  let fetches = 0;
  let status = 503;
  globalThis.fetch = async (url) => {
    fetches++;
    if (status !== 200) return new Response("", { status });
    const session = new URL(url, "http://localhost").searchParams.get("session_id");
    return Response.json({
      available: true,
      hostUrl: `http://host-${session}.office.localhost:18100/office-host.html`,
      moduleUrl: MODULE_URL,
    });
  };

  // First prefetch sees 503 -> first officeHostAvailability gets that exact 503 (1 network call).
  prefetchOfficeHost();
  await assert.rejects(officeHostAvailability("abc12345678901234567"), /503/);
  assert.equal(fetches, 1, "prefetch failure is delivered to the consumer instead of hidden");

  // Retry after 503 makes a fresh fetch and succeeds.
  status = 200;
  prefetchOfficeHost();
  const availability = await officeHostAvailability("def12345678901234567");
  assert.equal(availability.available, true);
  assert.equal(fetches, 2, "healthy prefetch is consumed without a duplicate roundtrip");
  await settle(15);
  assert.equal(globalThis.__officeModuleLoads, 1, "immutable SHA-256 module is imported once and cached");
});

test("OfficeSurface renders instant <OfficeContent> while ONLYOFFICE boots without .officeLoading, then swaps cleanly", async () => {
  let finishActivation;
  let mountOptions;
  globalThis.__officeFixture = {
    mount(_container, options) {
      mountOptions = options;
      const instance = {
        getState: () => ({ status: "ready", readonly: false, dirty: false, destroyed: false }),
        setReadonly(value) { options.onStateChange?.({ readonly: value }); },
        flushPendingSaves: async () => {},
        destroy: async () => {},
        save: async () => new File([await deck(3).arrayBuffer()], "slides.pptx"),
      };
      return {
        activate: () => new Promise((resolve) => { finishActivation = () => resolve(instance); }),
        destroy: instance.destroy,
      };
    },
  };
  globalThis.fetch = async (url) => {
    const address = String(url);
    if (address.includes("/api/documents/office-host")) {
      return Response.json({
        available: true,
        hostUrl: "http://host-stable.office.localhost:18100/office-host.html",
        moduleUrl: MODULE_URL,
      });
    }
    if (address.includes("/api/documents/office-preview")) {
      return Response.json({
        kind: "pptx",
        truncated: false,
        changeable: true,
        slides: [{ index: 1, title: "Instant Slide 1", blocks: [{ type: "paragraph", text: "Fast preview" }] }],
      });
    }
    throw new Error(`unexpected fetch ${address}`);
  };
  const controller = {
    identity: { kind: "project", projectId: "p1", path: "slides.pptx" },
    getState: () => ({ editorRevision: 0 }),
    hasLocalChanges: () => false,
    attachRichEditor: () => () => {},
    stageRichExport: async () => {},
    markRichEditorDirty() {},
  };

  const view = await render(h(OfficeSurface, {
    controller,
    bytes: deck(3),
    path: "slides.pptx",
    readOnly: false,
    mode: "edit",
  }));
  await view.act(() => settle(20));

  assert.ok(view.container.querySelector('[data-office-opening-preview="true"]'), "instant fallback preview is shown while ONLYOFFICE boots");
  assert.match(view.container.textContent, /Instant Slide 1/);
  assert.equal(view.container.querySelectorAll(".officeLoading").length, 0, "opening an installed editor never renders .officeLoading");
  assert.equal(mountOptions.mode, "edit");

  await view.act(async () => {
    finishActivation();
    await settle(20);
  });
  assert.equal(view.container.querySelector('[data-office-opening-preview="true"]'), null, "opening preview unmounts once ONLYOFFICE is ready");
  assert.equal(view.container.querySelector('[data-office-editor="true"]').style.visibility, "visible");
  await view.unmount();
});

test("OfficeSurface keeps up to 4 clean hidden editors warm during active switching and evicts oldest on 5th while protecting dirty tabs", async () => {
  const editors = new Map();
  globalThis.__officeFixture = {
    mount(_container, options) {
      const record = { fileName: options.fileName, mounts: (editors.get(options.fileName)?.mounts ?? 0) + 1, destroys: 0, dirty: false };
      editors.set(options.fileName, record);
      const instance = {
        getState: () => ({ status: "ready", readonly: false, dirty: record.dirty, destroyed: false }),
        setReadonly(value) { options.onStateChange?.({ readonly: value }); },
        flushPendingSaves: async () => {},
        destroy: async () => { record.destroys++; },
        save: async () => new File([], options.fileName),
      };
      return { activate: async () => instance, destroy: instance.destroy };
    },
  };
  globalThis.fetch = async (url) => {
    if (String(url).includes("/api/documents/office-host")) {
      return Response.json({
        available: true,
        hostUrl: "http://host-lru.office.localhost:18100/office-host.html",
        moduleUrl: MODULE_URL,
      });
    }
    return Response.json({ kind: "docx", truncated: false, notes: [], blocks: [{ type: "paragraph", text: "Doc" }] });
  };

  const makeController = (name, dirty = false) => ({
    identity: { kind: "project", projectId: "p1", path: name },
    getState: () => ({ editorRevision: 0 }),
    hasLocalChanges: () => dirty,
    attachRichEditor: () => () => {},
    stageRichExport: async () => {},
    markRichEditorDirty() {},
  });

  const c1 = makeController("doc1.docx", false);
  const c2 = makeController("doc2.docx", true); // dirty -> must NEVER hibernate!
  const c3 = makeController("doc3.docx", false);
  const c4 = makeController("doc4.docx", false);
  const c5 = makeController("doc5.docx", false);
  const c6 = makeController("doc6.docx", false);
  const bytes = new Blob(["docx"]);

  const v1 = await render(h(OfficeSurface, { controller: c1, bytes, path: "doc1.docx", readOnly: false, mode: "edit", paneVisible: true }));
  const v2 = await render(h(OfficeSurface, { controller: c2, bytes, path: "doc2.docx", readOnly: false, mode: "edit", paneVisible: true }));
  const v3 = await render(h(OfficeSurface, { controller: c3, bytes, path: "doc3.docx", readOnly: false, mode: "edit", paneVisible: true }));
  const v4 = await render(h(OfficeSurface, { controller: c4, bytes, path: "doc4.docx", readOnly: false, mode: "edit", paneVisible: true }));
  const v5 = await render(h(OfficeSurface, { controller: c5, bytes, path: "doc5.docx", readOnly: false, mode: "edit", paneVisible: true }));
  const v6 = await render(h(OfficeSurface, { controller: c6, bytes, path: "doc6.docx", readOnly: false, mode: "edit", paneVisible: true }));
  await v1.act(() => settle(25));

  // Hide 4 clean editors (doc1, doc3, doc4, doc5) + 1 dirty (doc2) -> all stay warm during active tab switching!
  await v1.rerender(h(OfficeSurface, { controller: c1, bytes, path: "doc1.docx", readOnly: false, mode: "edit", paneVisible: false }));
  await v2.rerender(h(OfficeSurface, { controller: c2, bytes, path: "doc2.docx", readOnly: false, mode: "edit", paneVisible: false }));
  await v3.rerender(h(OfficeSurface, { controller: c3, bytes, path: "doc3.docx", readOnly: false, mode: "edit", paneVisible: false }));
  await v4.rerender(h(OfficeSurface, { controller: c4, bytes, path: "doc4.docx", readOnly: false, mode: "edit", paneVisible: false }));
  await v5.rerender(h(OfficeSurface, { controller: c5, bytes, path: "doc5.docx", readOnly: false, mode: "edit", paneVisible: false }));
  await v1.act(() => settle(15));
  assert.equal(editors.get("doc1.docx").destroys, 0, "up to 4 clean hidden editors remain warm during rapid tab switches");
  assert.equal(editors.get("doc2.docx").destroys, 0, "dirty hidden editor is never evicted");
  assert.equal(editors.get("doc3.docx").destroys, 0);
  assert.equal(editors.get("doc4.docx").destroys, 0);
  assert.equal(editors.get("doc5.docx").destroys, 0);

  // Hide doc6 (5th clean hidden editor) -> oldest clean hidden editor (doc1) hibernates!
  await v6.rerender(h(OfficeSurface, { controller: c6, bytes, path: "doc6.docx", readOnly: false, mode: "edit", paneVisible: false }));
  await v6.act(() => settle(15));
  assert.equal(editors.get("doc1.docx").destroys, 1, "5th clean hidden editor evicts oldest clean hidden editor");
  assert.equal(editors.get("doc2.docx").destroys, 0, "dirty editor is still protected from hibernation");
  assert.equal(editors.get("doc3.docx").destroys, 0);
  assert.equal(editors.get("doc4.docx").destroys, 0);
  assert.equal(editors.get("doc5.docx").destroys, 0);
  assert.equal(editors.get("doc6.docx").destroys, 0);

  // Revisiting doc1 wakes it cleanly!
  await v1.rerender(h(OfficeSurface, { controller: c1, bytes, path: "doc1.docx", readOnly: false, mode: "edit", paneVisible: true }));
  await v1.act(() => settle(25));
  assert.equal(editors.get("doc1.docx").mounts, 2, "returning to a hibernated Office pane remounts cleanly");

  await v1.unmount();
  await v2.unmount();
  await v3.unmount();
  await v4.unmount();
  await v5.unmount();
  await v6.unmount();
});

test("OfficeFallbackPreview allows ETag caching on GET and applies content-visibility: auto chunking to large docs, sheets, and decks", async () => {
  const seen = [];
  let payload = {
    kind: "docx",
    truncated: false,
    changeable: true,
    notes: [],
    blocks: Array.from({ length: 65 }, (_, i) => ({ type: "paragraph", text: `Para ${i + 1}`, place: `p${i + 1}` })),
  };
  globalThis.fetch = async (url, init = {}) => {
    seen.push({ url: String(url), init });
    return Response.json(payload);
  };

  const docView = await render(h(OfficeFallbackPreview, { identity: { kind: "project", projectId: "p1", path: "big.docx" } }));
  await docView.act(() => settle(15));
  assert.equal(seen[0].init.cache, undefined, "initial GET omits cache: no-store so ETag/browser cache works");
  assert.equal(docView.container.querySelectorAll("[data-pick]").length, 65, "all DOCX places remain queryable");
  const docChunks = [...docView.container.querySelectorAll("div")].filter((el) => el.style.contentVisibility === "auto");
  assert.equal(docChunks.length, 3, "65 DOCX blocks split into 3 content-visibility: auto chunks (25+25+15)");
  await docView.unmount();

  payload = {
    kind: "xlsx",
    truncated: false,
    changeable: true,
    sheets: [{
      name: "Data",
      hidden: false,
      truncated: false,
      comments: [],
      charts: [],
      merged: [],
      rows: Array.from({ length: 120 }, (_, i) => ({ row: i + 1, cells: [{ text: String(i + 1) }] })),
    }],
  };
  const sheetView = await render(h(OfficeFallbackPreview, { identity: { kind: "project", projectId: "p1", path: "big.xlsx" } }));
  await sheetView.act(() => settle(15));
  assert.equal(sheetView.container.querySelectorAll("[data-row]").length, 120, "all XLSX rows remain queryable");
  const tbodies = [...sheetView.container.querySelectorAll("tbody")];
  assert.equal(tbodies.length, 3, "120 XLSX rows split into 3 content-visibility: auto tbody chunks (50+50+20)");
  assert.ok(tbodies.every((tbody) => tbody.style.contentVisibility === "auto"));
  await sheetView.unmount();

  payload = {
    kind: "pptx",
    truncated: false,
    changeable: true,
    slides: Array.from({ length: 12 }, (_, i) => ({ index: i + 1, title: `Slide ${i + 1}`, blocks: [] })),
  };
  const deckView = await render(h(OfficeFallbackPreview, { bytes: new Blob(["pptx"]), name: "big.pptx" }));
  await deckView.act(() => settle(15));
  assert.equal(seen.at(-1).init.cache, "no-store", "POST blob preview keeps cache: no-store");
  const slides = [...deckView.container.querySelectorAll("[data-slide]")];
  assert.equal(slides.length, 12);
  assert.ok(slides.every((slide) => slide.style.contentVisibility === "auto"));
  await deckView.unmount();
});
