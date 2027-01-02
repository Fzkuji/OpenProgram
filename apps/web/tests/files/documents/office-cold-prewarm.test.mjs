// Wave 3 regression tests for cold ONLYOFFICE open, Frame-0 instant <OfficeContent>,
// proactive idle pre-warming, and hover/pointerdown intent prefetch.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import { afterEach, test } from "node:test";
import { installLoader, STUBS } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

const MODULE_HASH = "e".repeat(64);
const MODULE_URL = `/api/documents/office-module/${MODULE_HASH}.js`;

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/components/animated-icons": "export const FileTextIcon = () => null;",
    "@/components/ui/button": "export const buttonVariants = () => ''; export const Button = 'button';",
    "@/components/ui/spinner": "export const Spinner = () => null;",
    "@/components/ui/badge": "export const Badge = ({ children }) => children;",
    "@/components/ui/delayed-skeleton": "export const DelayedLoading = () => null;",
    "@/lib/nav/use-app-router": "export const useAppRouter = () => ({ push() {} });",
    "@/lib/tabs/center-tabs-store": "const state = { tabs: [], activeId: null, fileSectionRequests: {}, consumeFileSection() {} }; export const useCenterTabs = Object.assign((fn) => fn(state), { getState: () => state });",
    "@/lib/tabs/panes/held-file-panes": "export const useHeldFilePanes = () => [];",
  },
  replace: {
    "/components/center-tabs/files/file-tab-pane.tsx": "import { createElement as h } from 'react'; export const FileTabPane = ({ path }) => h('div', { 'data-lazy-pane': path }, path);",
  },
});

registerHooks({
  resolve(specifier, context, next) {
    if (specifier === MODULE_URL) {
      return {
        url: "data:text/javascript," + encodeURIComponent(`
          globalThis.__w3ModuleLoads = (globalThis.__w3ModuleLoads ?? 0) + 1;
          export const mountOfficeEditor = (...args) => globalThis.__w3OfficeFixture.mount(...args);
        `),
        shortCircuit: true,
      };
    }
    return next(specifier, context);
  },
});

installDom();

if (typeof HTMLElement.prototype.moveBefore !== "function") {
  HTMLElement.prototype.moveBefore = function moveBefore(node, child) {
    this.insertBefore(node, child ?? null);
  };
}

const { createElement: h } = await import("react");
const {
  OFFICE_EDITOR_DISABLED,
  createBoundOfficeEditor,
  evictParkedOfficeEditors,
  invalidateOfficeHostCache,
  isOfficeDocumentPath,
  officeHostAvailability,
  peekCachedOfficeHostAvailability,
  prefetchOfficeDocumentIntent,
  prefetchOfficePreview,
  prewarmOfficeRuntimeOnIdle,
} = await import("../../../lib/documents/office-editor.ts");
const { OfficeContent } = await import("../../../components/files/surfaces/office-content.tsx");
const { OfficeSurface } = await import("../../../components/files/surfaces/office-surface.tsx");
const { PersistentFilePanes, extractOfficeIntentTarget } = await import("../../../components/center-tabs/files/persistent-file-panes.tsx");

const settle = (ms = 20) => new Promise((resolve) => setTimeout(resolve, ms));

function createOfficeMountHarness({ deferActivate = false } = {}) {
  const mounts = [];
  globalThis.__w3OfficeFixture = {
    mount(container, options) {
      const iframe = document.createElement("iframe");
      iframe.src = "about:blank";
      container.replaceChildren(iframe);
      let finishActivation = null;
      const record = {
        container,
        options,
        iframe,
        activations: 0,
        destroys: 0,
        readonly: Boolean(options.readonly),
        destroyed: false,
        phase: "waiting-for-activation",
        resolveActivation() {
          finishActivation?.();
        },
      };
      mounts.push(record);
      const instance = {
        getState: () => ({ status: record.destroyed ? "destroyed" : "ready", readonly: record.readonly, dirty: false, destroyed: record.destroyed }),
        setReadonly(value) {
          record.readonly = value;
          record.options.onStateChange?.({ readonly: value });
        },
        flushPendingSaves: async () => {},
        save: async () => new File([new Uint8Array([1, 2, 3])], record.options.fileName || "doc.docx"),
        destroy: async () => {
          record.destroys++;
          record.destroyed = true;
          record.phase = "destroyed";
          iframe.remove();
        },
      };
      return {
        getState: () => ({ phase: record.phase }),
        activate: () => {
          record.activations++;
          if (deferActivate) {
            return new Promise((resolve) => {
              finishActivation = () => {
                record.phase = "ready";
                record.options.onReady?.();
                resolve(instance);
              };
            });
          }
          record.phase = "ready";
          record.options.onReady?.();
          return Promise.resolve(instance);
        },
        destroy: instance.destroy,
      };
    },
  };
  return { mounts };
}

function makeController(path, revision = "rev-1") {
  const identity = { kind: "project", projectId: "proj-w3", path };
  return {
    identity,
    getState: () => ({ editorRevision: 0, snapshot: { revision }, draft: null, status: "idle", restoring: false, renaming: false, externalChanged: false }),
    hasLocalChanges: () => false,
    attachRichEditor: () => () => {},
    stageRichExport: async () => {},
    markRichEditorDirty() {},
    flush: async () => {},
  };
}

function setVisibility(state) {
  Object.defineProperty(document, "visibilityState", { configurable: true, value: state });
}

afterEach(() => {
  setVisibility("visible");
  invalidateOfficeHostCache();
  evictParkedOfficeEditors();
  delete globalThis.__w3OfficeFixture;
  document.body.innerHTML = "";
});

test("OfficeContent statically imports OfficeFallbackPreview (no React.lazy waterfall) and renders without bytes via identity", async () => {
  const source = readFileSync(new URL("../../../components/files/surfaces/office-content.tsx", import.meta.url), "utf8");
  assert.doesNotMatch(source, /\blazy\s*\(/, "OfficeContent must not introduce a nested React.lazy chunk waterfall");
  assert.doesNotMatch(source, /<Suspense\b/, "OfficeContent must render OfficeFallbackPreview synchronously");

  const previewUrls = [];
  globalThis.fetch = async (url) => {
    previewUrls.push(String(url));
    return Response.json({
      kind: "docx",
      blocks: [{ type: "paragraph", text: "Instant DOCX first frame" }],
      notes: [],
      truncated: false,
    });
  };

  const controller = makeController("report.docx", "rev-doc-1");
  const view = await render(h(OfficeContent, { controller, path: "report.docx", silentError: true }));
  await view.act(() => settle(25));
  assert.equal(previewUrls.length, 1);
  assert.match(previewUrls[0], /\/api\/documents\/office-preview\?project_id=proj-w3&path=report\.docx/);
  assert.match(view.container.textContent, /Instant DOCX first frame/);
  await view.unmount();
});

test("prewarmOfficeRuntimeOnIdle skips when hidden, pre-mounts one standby host when visible, and avoids poisoning cache on failure", async () => {
  const { mounts } = createOfficeMountHarness();
  let hostFetches = 0;
  let hostMode = "503";
  globalThis.fetch = async (url) => {
    const address = String(url);
    if (address.includes("/api/documents/office-host")) {
      hostFetches++;
      if (hostMode === "503") return new Response("", { status: 503 });
      if (hostMode === "disabled") return Response.json({ available: false, reason: OFFICE_EDITOR_DISABLED });
      const session = new URL(address, "http://localhost").searchParams.get("session_id");
      return Response.json({
        available: true,
        hostUrl: `http://host-${session}.office.localhost:18100/office-host.html`,
        moduleUrl: MODULE_URL,
        packageVersion: "0.3.34",
        hostBuildId: "build-w3",
        assetManifestDigest: "digest-w3",
      });
    }
    throw new Error(`unexpected fetch ${address}`);
  };

  // Hidden document must never trigger idle prewarm.
  setVisibility("hidden");
  assert.equal(await prewarmOfficeRuntimeOnIdle(), false);
  assert.equal(hostFetches, 0);
  assert.equal(mounts.length, 0);

  // Opportunistic 503 during idle prewarm must NOT poison the next real user open.
  setVisibility("visible");
  assert.equal(await prewarmOfficeRuntimeOnIdle(), false);
  assert.equal(hostFetches, 1);
  assert.equal(peekCachedOfficeHostAvailability(), null);
  hostMode = "ok";
  const direct = await officeHostAvailability("session0000000000001");
  assert.equal(direct.available, true);
  assert.equal(hostFetches, 2, "real open fetches fresh after opportunistic idle 503");

  // Reset and run healthy idle prewarm -> pre-mounts 1 standby host and warms cache.
  invalidateOfficeHostCache();
  hostFetches = 0;
  assert.equal(await prewarmOfficeRuntimeOnIdle(), true);
  assert.equal(hostFetches, 1);
  assert.equal(mounts.length, 1);
  assert.equal(mounts[0].activations, 0, "standby host waits without activating WASM/SDK");
  assert.equal(peekCachedOfficeHostAvailability()?.available, true);

  // Second call is a strict one-shot no-op.
  assert.equal(await prewarmOfficeRuntimeOnIdle(), false);
  assert.equal(hostFetches, 1);
  assert.equal(mounts.length, 1);

  // Next brand-new Office open reuses cached availability (with rewritten sessionId)
  // and claims the prewarmed standby iframe via moveBefore with 0 new mounts!
  const avail = await officeHostAvailability("session0000000000002");
  assert.equal(hostFetches, 1, "warm healthy cache avoids duplicate /api/documents/office-host roundtrip");
  assert.match(avail.hostUrl, /host-session0000000000002\.office\.localhost/);

  const host = document.createElement("div");
  document.body.appendChild(host);
  const standbyIframe = mounts[0].iframe;
  const editor = await createBoundOfficeEditor({
    container: host,
    controller: makeController("cold-first.docx", "rev-c1"),
    bytes: new Blob(["docx"]),
    fileName: "cold-first.docx",
    hostUrl: avail.hostUrl,
    moduleUrl: avail.moduleUrl,
    packageVersion: avail.packageVersion,
    hostBuildId: avail.hostBuildId,
    assetManifestDigest: avail.assetManifestDigest,
    initialMode: "edit",
  });
  assert.equal(mounts.length, 1, "first cold Office open claimed the idle-prewarmed standby host");
  assert.equal(mounts[0].activations, 1);
  assert.equal(host.querySelector(":scope > iframe"), standbyIframe);
  await editor.destroyNow();
});

test("prefetchOfficeDocumentIntent ignores non-Office paths, warms standby host for editable Office, and deduplicates preview warmup", async () => {
  const { mounts } = createOfficeMountHarness();
  const requests = [];
  globalThis.fetch = async (url) => {
    const address = String(url);
    requests.push(address);
    if (address.includes("/api/documents/office-host")) {
      return Response.json({
        available: true,
        hostUrl: "http://host-intent.office.localhost:18100/office-host.html",
        moduleUrl: MODULE_URL,
        packageVersion: "0.3.34",
        hostBuildId: "build-w3",
        assetManifestDigest: "digest-w3",
      });
    }
    if (address.includes("/api/documents/office-preview")) {
      return Response.json({ kind: "pptx", slides: [], truncated: false });
    }
    throw new Error(`unexpected fetch ${address}`);
  };

  assert.equal(isOfficeDocumentPath("src/app.tsx"), false);
  assert.equal(isOfficeDocumentPath("docs/deck.pptx"), true);
  assert.equal(isOfficeDocumentPath("notes/memo.rtf"), true);

  // Non-Office path does zero work.
  prefetchOfficeDocumentIntent({ path: "src/app.tsx", projectId: "p1", warmPreview: true });
  await settle(20);
  assert.equal(requests.length, 0);

  // Content-only .rtf warms preview only, never booting a standby ONLYOFFICE host.
  prefetchOfficeDocumentIntent({ path: "notes/memo.rtf", projectId: "p1", warmPreview: true });
  await settle(20);
  assert.equal(mounts.length, 0);
  assert.equal(requests.filter((u) => u.includes("/api/documents/office-preview")).length, 1);

  // Pointerdown on deck.pptx warms availability + standby host + deduplicated preview.
  prefetchOfficeDocumentIntent({ path: "docs/deck.pptx", projectId: "p1", warmPreview: true });
  prefetchOfficeDocumentIntent({ path: "docs/deck.pptx", projectId: "p1", warmPreview: true });
  await settle(30);
  assert.equal(mounts.length, 1, "hover/pointerdown warms one standby host");
  assert.equal(requests.filter((u) => u.includes("deck.pptx")).length, 1, "preview warmup deduplicates rapid repeats");
});

test("OfficeSurface renders Frame-0 instant preview before bytes arrive, keeps it mounted across bytes arrival, and skips preview on parked reopen", async () => {
  const { mounts } = createOfficeMountHarness({ deferActivate: true });
  let previewFetches = 0;
  globalThis.fetch = async (url) => {
    const address = String(url);
    if (address.includes("/api/documents/office-host")) {
      return Response.json({
        available: true,
        hostUrl: "http://host-early.office.localhost:18100/office-host.html",
        moduleUrl: MODULE_URL,
        packageVersion: "0.3.34",
        hostBuildId: "build-w3",
        assetManifestDigest: "digest-w3",
      });
    }
    if (address.includes("/api/documents/office-preview")) {
      previewFetches++;
      return Response.json({
        kind: "docx",
        blocks: [{ type: "paragraph", text: "Frame-0 preview paragraph" }],
        notes: [],
        truncated: false,
      });
    }
    throw new Error(`unexpected fetch ${address}`);
  };

  // Prewarm idle host so peekCachedOfficeHostAvailability() is synchronously hot.
  assert.equal(await prewarmOfficeRuntimeOnIdle(), true);
  assert.equal(mounts.length, 1);

  const controller = makeController("report.docx", "rev-early");
  // Render 1: bytes still undefined (controller.load() in flight).
  const view = await render(h(OfficeSurface, {
    controller,
    bytes: undefined,
    path: "report.docx",
    readOnly: false,
    mode: "edit",
  }));
  await view.act(() => settle(25));
  const previewNode = view.container.querySelector('[data-office-opening-preview="true"]');
  assert.ok(previewNode, "opening preview mounts immediately on Frame 0 before bytes arrive");
  assert.match(previewNode.textContent, /Frame-0 preview paragraph/);
  assert.equal(previewFetches, 1);
  assert.equal(mounts[0].activations, 0, "ONLYOFFICE does not activate before bytes arrive");

  // Render 2: bytes arrive -> same preview node stays mounted (0 flicker, 0 duplicate preview fetch!)
  // while ONLYOFFICE activates the claimed standby host.
  const bytes = new Blob(["docx-bytes"]);
  await view.rerender(h(OfficeSurface, {
    controller,
    bytes,
    path: "report.docx",
    readOnly: false,
    mode: "edit",
  }));
  await view.act(() => settle(25));
  assert.equal(view.container.querySelector('[data-office-opening-preview="true"]'), previewNode, "preview stays mounted without unmounting when bytes arrive");
  assert.equal(previewFetches, 1, "zero duplicate /api/documents/office-preview requests");
  assert.equal(mounts.length, 1, "claimed idle-prewarmed standby host");
  assert.equal(mounts[0].activations, 1);

  // Finish ONLYOFFICE activation -> opening preview unmounts cleanly and editor becomes visible.
  await view.act(async () => {
    mounts[0].resolveActivation();
    await settle(25);
  });
  assert.equal(view.container.querySelector('[data-office-opening-preview="true"]'), null);
  assert.equal(view.container.querySelector('[data-office-editor="true"]').style.visibility, "visible");

  // Close the unmodified editor (parks live iframe via moveBefore), then reopen:
  // parked reopen must skip /api/documents/office-preview completely!
  await view.unmount();
  const reopen = await render(h(OfficeSurface, {
    controller: makeController("report.docx", "rev-early"),
    bytes,
    path: "report.docx",
    readOnly: false,
    mode: "edit",
  }));
  try {
    await reopen.act(() => settle(25));
    assert.equal(previewFetches, 1, "instant parked reopen does not trigger unnecessary fallback preview fetch");
    assert.equal(reopen.container.querySelector('[data-office-opening-preview="true"]'), null);
    assert.equal(reopen.container.querySelector('[data-office-editor="true"] > iframe'), mounts[0].iframe);
  } finally {
    await reopen.unmount();
  }
});

test("extractOfficeIntentTarget resolves Shadow DOM file-tree rows, chat file links, and ignores folders/non-Office files", () => {
  const row = document.createElement("div");
  row.setAttribute("data-item-path", "reports/Q4.docx");
  row.setAttribute("data-item-type", "file");
  const label = document.createElement("span");
  row.appendChild(label);
  const fakeEvent = (pathNodes) => ({ composedPath: () => pathNodes, target: pathNodes[0] });

  assert.deepEqual(extractOfficeIntentTarget(fakeEvent([label, row])), { path: "reports/Q4.docx", absolute: false });

  const folder = document.createElement("div");
  folder.setAttribute("data-item-path", "reports.docx/");
  folder.setAttribute("data-item-type", "folder");
  assert.equal(extractOfficeIntentTarget(fakeEvent([folder])), null);

  const codeRow = document.createElement("div");
  codeRow.setAttribute("data-item-path", "src/index.ts");
  assert.equal(extractOfficeIntentTarget(fakeEvent([codeRow])), null);

  const chatLink = document.createElement("button");
  chatLink.setAttribute("data-file-path", "/Users/alice/work/deck.pptx");
  assert.deepEqual(extractOfficeIntentTarget(fakeEvent([chatLink])), { path: "/Users/alice/work/deck.pptx", absolute: true });

  const breadcrumb = document.createElement("button");
  breadcrumb.setAttribute("data-path", "budget/sheet.xlsx");
  assert.deepEqual(extractOfficeIntentTarget(fakeEvent([breadcrumb])), { path: "budget/sheet.xlsx", absolute: false });
});

test("PersistentFilePanes renders directDocumentWindow synchronously without Suspense and locks renderer mode per visited pane", async () => {
  let directMounts = 0;
  let directUnmounts = 0;
  const DirectDoc = ({ path }) => {
    directMounts++;
    return h("div", { "data-direct-doc": path }, path);
  };
  const tabs1 = [{ id: "t1", kind: "file", projectId: "p1", path: "early.docx" }];
  const layouts1 = new Map([["t1", { className: "pane" }]]);
  const view = await render(h(PersistentFilePanes, {
    tabs: tabs1,
    activeFileIds: new Set(["t1"]),
    layouts: layouts1,
    directDocumentWindow: null,
  }));
  await view.act(() => settle(10));
  assert.equal(view.container.querySelector("[data-direct-doc]"), null, "pane opened before preload keeps FileTabPane");

  // Once preload resolves, existing pane stays on FileTabPane (zero remount),
  // while newly opened Office pane mounts DirectDoc directly without React.lazy/Suspense.
  const tabs2 = [...tabs1, { id: "t2", kind: "file", projectId: "p1", path: "fast.docx" }];
  const layouts2 = new Map([["t1", { className: "pane" }], ["t2", { className: "pane" }]]);
  await view.rerender(h(PersistentFilePanes, {
    tabs: tabs2,
    activeFileIds: new Set(["t2"]),
    layouts: layouts2,
    directDocumentWindow: DirectDoc,
  }));
  await view.act(() => settle(10));
  assert.equal(view.container.querySelector('[data-direct-doc="early.docx"]'), null, "existing pane never swaps renderer");
  assert.ok(view.container.querySelector('[data-lazy-pane="early.docx"]'), "existing pane stays on FileTabPane");
  assert.ok(view.container.querySelector('[data-direct-doc="fast.docx"]'), "new pane renders preloaded DocumentWindow directly");
  assert.ok(directMounts >= 1 && directUnmounts === 0);
  await view.unmount();
});
