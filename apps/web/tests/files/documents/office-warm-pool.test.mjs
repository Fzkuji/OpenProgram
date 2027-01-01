// Regression tests for Track O1 (Sub-Second ONLYOFFICE Warm Pooling, Standby Host Prewarm,
// Visibility-Aware Deferred Fidelity Probe, and O2 Active Editor Registry).
import assert from "node:assert/strict";
import { deflateRawSync } from "node:zlib";
import { registerHooks } from "node:module";
import { afterEach, test } from "node:test";
import { installLoader, STUBS } from "../../_support/load.mjs";
import { installDom } from "../../_support/dom.mjs";

const MODULE_HASH = "d".repeat(64);
const MODULE_URL = `/api/documents/office-module/${MODULE_HASH}.js`;

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
  },
});

registerHooks({
  resolve(specifier, context, next) {
    if (specifier === MODULE_URL) {
      return {
        url: "data:text/javascript," + encodeURIComponent(`
          export const mountOfficeEditor = (...args) => globalThis.__warmPoolFixture.mount(...args);
        `),
        shortCircuit: true,
      };
    }
    return next(specifier, context);
  },
});

installDom();

// Simulate Chromium 133+ / Electron 45+ Element.prototype.moveBefore in JSDOM.
if (typeof HTMLElement.prototype.moveBefore !== "function") {
  HTMLElement.prototype.moveBefore = function moveBefore(node, child) {
    this.insertBefore(node, child ?? null);
  };
}

const {
  createBoundOfficeEditor,
  evictParkedOfficeEditors,
  getActiveOfficeEditor,
  hasParkedOfficeEditor,
  invalidateOfficeHostCache,
  listActiveOfficeEditors,
  prewarmOfficeHost,
  subscribeActiveOfficeEditors,
} = await import("../../../lib/documents/office-editor.ts");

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

function createHarness() {
  const mounts = [];
  globalThis.__warmPoolFixture = {
    mount(container, options) {
      const iframe = document.createElement("iframe");
      iframe.src = "about:blank";
      container.replaceChildren(iframe);
      const record = {
        container,
        options,
        iframe,
        activations: 0,
        destroys: 0,
        saves: 0,
        readonly: Boolean(options.readonly),
        dirty: false,
        destroyed: false,
        pluginCalls: [],
        phase: "waiting-for-activation",
      };
      mounts.push(record);
      const instance = {
        getState: () => ({ status: record.destroyed ? "destroyed" : "ready", readonly: record.readonly, dirty: record.dirty, destroyed: record.destroyed }),
        setReadonly(value) {
          record.readonly = value;
          record.options.onStateChange?.({ readonly: value });
        },
        flushPendingSaves: async () => {},
        save: async () => {
          record.saves++;
          return new File([await deck(3).arrayBuffer()], record.options.fileName || "doc.pptx");
        },
        invokePlugin: async (guid, payload) => {
          record.pluginCalls.push({ guid, payload });
          return { ok: true, echoed: payload };
        },
        destroy: async () => {
          record.destroys++;
          record.destroyed = true;
          record.phase = "destroyed";
          iframe.remove();
        },
      };
      return {
        getState: () => ({ phase: record.phase }),
        activate: async () => {
          record.activations++;
          record.phase = "ready";
          record.options.onPluginReady?.(record.options.plugins?.autostart?.[0]);
          record.options.onReady?.();
          return instance;
        },
        destroy: instance.destroy,
      };
    },
  };
  return { mounts };
}

function makeController(path, revision = "rev-1") {
  let attached = 0;
  let detached = 0;
  let flushes = 0;
  const identity = { kind: "project", projectId: "p1", path };
  return {
    identity,
    get counts() { return { attached, detached, flushes }; },
    getState: () => ({ editorRevision: 0, snapshot: { revision }, draft: null, status: "idle", restoring: false, renaming: false, externalChanged: false }),
    hasLocalChanges: () => false,
    attachRichEditor: () => {
      attached++;
      return () => { detached++; };
    },
    stageRichExport: async () => {},
    markRichEditorDirty() {},
    flush: async () => { flushes++; },
  };
}

const settle = (ms = 15) => new Promise((resolve) => setTimeout(resolve, ms));

afterEach(() => {
  invalidateOfficeHostCache();
  evictParkedOfficeEditors();
  delete globalThis.__warmPoolFixture;
  document.body.innerHTML = "";
});

test("clean unmodified Office editor parks via moveBefore on close and re-claims instantaneously on reopen with exact same iframe", async () => {
  const { mounts } = createHarness();
  const c1 = makeController("report.docx", "rev-a");
  const host1 = document.createElement("div");
  document.body.appendChild(host1);

  const editor1 = await createBoundOfficeEditor({
    container: host1,
    controller: c1,
    bytes: new Blob(["docx"]),
    fileName: "report.docx",
    hostUrl: "http://host-1.office.localhost:18100/office-host.html",
    moduleUrl: MODULE_URL,
    initialMode: "edit",
    allowWarmPark: true,
    revision: "rev-a",
  });
  const originalIframe = host1.querySelector(":scope > iframe");
  assert.ok(originalIframe, "iframe is a direct child of host");
  assert.equal(mounts.length, 1);
  assert.equal(c1.counts.attached, 1);

  // Closing parks the live iframe out of host1 and detaches controller c1 cleanly.
  await editor1.destroy();
  assert.equal(host1.querySelector(":scope > iframe"), null, "iframe leaves closed host container");
  assert.equal(mounts[0].destroys, 0, "underlying ONLYOFFICE iframe stays alive in warm park");
  assert.equal(c1.counts.detached, 1, "closed controller detaches cleanly");
  assert.equal(hasParkedOfficeEditor(c1.identity, "rev-a", false), true);
  host1.remove();

  // Reopening the exact same file & revision re-claims the live iframe in 0 mounts!
  const c2 = makeController("report.docx", "rev-a");
  const host2 = document.createElement("div");
  document.body.appendChild(host2);
  let readonlySync;
  const editor2 = await createBoundOfficeEditor({
    container: host2,
    controller: c2,
    bytes: new Blob(["docx"]),
    fileName: "report.docx",
    hostUrl: "http://host-2.office.localhost:18100/office-host.html",
    moduleUrl: MODULE_URL,
    initialMode: "edit",
    allowWarmPark: true,
    revision: "rev-a",
    onReadonlyChange: (value) => { readonlySync = value; },
  });
  assert.equal(mounts.length, 1, "re-claim performs ZERO new mountOfficeEditor calls");
  assert.equal(host2.querySelector(":scope > iframe"), originalIframe, "exact same live iframe restored via moveBefore");
  assert.equal(c2.counts.attached, 1, "re-claimed editor attaches to new controller");
  assert.equal(readonlySync, false, "readonly state synced immediately on re-claim");
  assert.equal(hasParkedOfficeEditor(c2.identity, "rev-a", false), false);

  await editor2.destroyNow();
  assert.equal(mounts[0].destroys, 1, "destroyNow bypasses warm pool and destroys iframe immediately");
});

test("parked editor is NEVER reused when disk revision changes or when document was edited before close", async () => {
  const { mounts } = createHarness();
  const c1 = makeController("deck.pptx", "rev-1");
  const host1 = document.createElement("div");
  document.body.appendChild(host1);

  const editor1 = await createBoundOfficeEditor({
    container: host1,
    controller: c1,
    bytes: deck(3),
    fileName: "deck.pptx",
    hostUrl: "http://host-1.office.localhost:18100/office-host.html",
    moduleUrl: MODULE_URL,
    initialMode: "edit",
    allowWarmPark: true,
    revision: "rev-1",
    deferFidelityCheck: true,
    fidelityProbeDelayMs: 60_000,
  });
  await editor1.destroy();
  assert.equal(mounts[0].destroys, 0);

  // Reopen same path with a NEW disk revision -> stale parked rev-1 MUST be destroyed and fresh host mounted!
  const c2 = makeController("deck.pptx", "rev-2");
  const host2 = document.createElement("div");
  document.body.appendChild(host2);
  const editor2 = await createBoundOfficeEditor({
    container: host2,
    controller: c2,
    bytes: deck(3),
    fileName: "deck.pptx",
    hostUrl: "http://host-2.office.localhost:18100/office-host.html",
    moduleUrl: MODULE_URL,
    initialMode: "edit",
    allowWarmPark: true,
    revision: "rev-2",
    deferFidelityCheck: true,
    fidelityProbeDelayMs: 60_000,
  });
  assert.equal(mounts[0].destroys, 1, "stale revision parked iframe is destroyed immediately");
  assert.equal(mounts.length, 2, "new revision boots fresh ONLYOFFICE host");

  // Simulate user editing editor2 before closing -> MUST NOT park (prevents stale undo history).
  mounts[1].options.onDirtyChange(true, editor2);
  mounts[1].options.onDirtyChange(false, editor2);
  await editor2.destroy();
  assert.equal(mounts[1].destroys, 1, "edited editor destroys cleanly on close instead of parking");
  assert.equal(hasParkedOfficeEditor(c2.identity, "rev-2", false), false);
});

test("prewarmOfficeHost mounts standby iframe once and next brand-new Office open claims it via moveBefore", async () => {
  const { mounts } = createHarness();
  const availability = {
    available: true,
    hostUrl: "http://host-standby.office.localhost:18100/office-host.html",
    moduleUrl: MODULE_URL,
    packageVersion: "0.3.34",
    hostBuildId: "build-1",
    assetManifestDigest: "digest-1",
  };
  const prewarmed = await prewarmOfficeHost(availability);
  assert.equal(prewarmed, true);
  assert.equal(mounts.length, 1);
  assert.equal(mounts[0].activations, 0, "standby host waits in waiting-for-activation without booting WASM");
  const standbyIframe = mounts[0].iframe;

  const controller = makeController("brand-new.xlsx", "rev-x");
  const host = document.createElement("div");
  document.body.appendChild(host);
  const editor = await createBoundOfficeEditor({
    container: host,
    controller,
    bytes: new Blob(["xlsx"]),
    fileName: "brand-new.xlsx",
    hostUrl: availability.hostUrl,
    moduleUrl: MODULE_URL,
    packageVersion: "0.3.34",
    hostBuildId: "build-1",
    assetManifestDigest: "digest-1",
    initialMode: "edit",
    deferFidelityCheck: true,
    fidelityProbeDelayMs: 60_000,
  });

  assert.equal(mounts.length, 1, "brand-new file claimed the prewarmed standby host instead of mounting a 2nd iframe");
  assert.equal(mounts[0].activations, 1, "standby host activated once");
  assert.equal(mounts[0].options.fileName, "brand-new.xlsx", "standby options rebound to real fileName before activate");
  assert.equal("emptyType" in mounts[0].options, false, "placeholder emptyType removed before activate");
  assert.equal(host.querySelector(":scope > iframe"), standbyIframe, "standby iframe moved directly into target host");
  await editor.destroyNow();
});

test("visibility-aware deferred fidelity probe pauses while tab is hidden and runs only when visible", async () => {
  const { mounts } = createHarness();
  const controller = makeController("slides.pptx", "rev-vis");
  const host = document.createElement("div");
  document.body.appendChild(host);

  let visible = true;
  const editor = await createBoundOfficeEditor({
    container: host,
    controller,
    bytes: deck(3),
    fileName: "slides.pptx",
    hostUrl: "http://host-vis.office.localhost:18100/office-host.html",
    moduleUrl: MODULE_URL,
    initialMode: "edit",
    isVisible: () => visible,
    deferFidelityCheck: true,
    fidelityProbeDelayMs: 30,
  });

  // Immediately switch away to another tab (e.g. CSV) before 30ms fires!
  visible = false;
  editor.setPaneVisible(false);
  await settle(65);
  assert.equal(mounts[0].saves, 0, "hidden Office tab must NOT run background fidelity save while user views another tab");

  // Returning to the Office tab resumes the probe cleanly.
  visible = true;
  editor.setPaneVisible(true);
  await settle(65);
  assert.equal(mounts[0].saves, 1, "deferred fidelity probe runs once tab returns to visible and settles");
  await editor.destroyNow();
});

test("active Office editor registry publishes O2 handle globally, tracks readonly transitions, and survives warm park/re-claim", async () => {
  const { mounts } = createHarness();
  const globalRegistry = globalThis[Symbol.for("openprogram.office.activeEditors")];
  assert.ok(globalRegistry && typeof globalRegistry.get === "function" && typeof globalRegistry.list === "function" && typeof globalRegistry.subscribe === "function");

  let events = 0;
  const unsub = subscribeActiveOfficeEditors(() => { events++; });
  try {
    const c1 = makeController("live.docx", "rev-live");
    const host1 = document.createElement("div");
    document.body.appendChild(host1);
    const editor1 = await createBoundOfficeEditor({
      container: host1,
      controller: c1,
      bytes: new Blob(["docx"]),
      fileName: "live.docx",
      hostUrl: "http://host-o2.office.localhost:18100/office-host.html",
      moduleUrl: MODULE_URL,
      initialMode: "edit",
      allowWarmPark: true,
      revision: "rev-live",
      selection: { plugin: "asc.{live-plugin}", configUrl: "/sel/config.json" },
    });

    const handle = getActiveOfficeEditor("project:p1:live.docx");
    assert.ok(handle);
    assert.equal(globalRegistry.get("project:p1:live.docx"), handle);
    assert.equal(listActiveOfficeEditors().length, 1);
    assert.equal(handle.kind, "word");
    assert.equal(handle.pluginGuid, "asc.{live-plugin}");
    assert.equal(handle.isEditable(), true);

    const beforeReadonlyEvents = events;
    editor1.setReadonly(true);
    assert.equal(handle.isEditable(), false);
    assert.equal(events, beforeReadonlyEvents + 1, "readonly transition notifies subscribers");
    editor1.setReadonly(false);
    assert.equal(handle.isEditable(), true);

    const result = await handle.invokePlugin({ command: "read_selection" });
    assert.deepEqual(result, { ok: true, echoed: { command: "read_selection" } });
    await handle.flush();
    assert.equal(c1.counts.flushes, 1);

    // Parking removes handle from active registry (read-only plugin call kept it parkable); re-claiming re-registers it!
    await editor1.destroy();
    assert.equal(getActiveOfficeEditor("project:p1:live.docx"), null, "parked editor is not listed as active");

    const c2 = makeController("live.docx", "rev-live");
    const host2 = document.createElement("div");
    document.body.appendChild(host2);
    const editor2 = await createBoundOfficeEditor({
      container: host2,
      controller: c2,
      bytes: new Blob(["docx"]),
      fileName: "live.docx",
      hostUrl: "http://host-o2-2.office.localhost:18100/office-host.html",
      moduleUrl: MODULE_URL,
      initialMode: "edit",
      allowWarmPark: true,
      revision: "rev-live",
      selection: { plugin: "asc.{live-plugin}", configUrl: "/sel/config.json" },
    });
    const handle2 = getActiveOfficeEditor("project:p1:live.docx");
    assert.ok(handle2, "re-claimed editor is active again");
    await handle2.flush();
    assert.equal(c2.counts.flushes, 1, "flush delegates to the newly attached controller");

    // A state-changing live command (e.g. set_track_changes) marks the editor altered so close destroys instead of parking!
    await handle2.invokePlugin({ command: "set_track_changes", enabled: true });
    await editor2.destroy();
    assert.equal(mounts[0].destroys, 1, "non-read live command prevents parking altered editor");
    assert.equal(hasParkedOfficeEditor(c2.identity, "rev-live", false), false);
    assert.equal(getActiveOfficeEditor("project:p1:live.docx"), null);
  } finally {
    unsub();
  }
});

test("tryParkForReuse remains atomic when moveBefore throws, falling back to realDestroy and detaching controller cleanly", async () => {
  const { mounts } = createHarness();
  const c1 = makeController("atomic.docx", "rev-atom");
  const host1 = document.createElement("div");
  document.body.appendChild(host1);
  const editor = await createBoundOfficeEditor({
    container: host1,
    controller: c1,
    bytes: new Blob(["docx"]),
    fileName: "atomic.docx",
    hostUrl: "http://host-atom.office.localhost:18100/office-host.html",
    moduleUrl: MODULE_URL,
    initialMode: "edit",
    allowWarmPark: true,
    revision: "rev-atom",
  });
  const origMoveBefore = HTMLElement.prototype.moveBefore;
  HTMLElement.prototype.moveBefore = () => { throw new DOMException("move failed"); };
  try {
    await editor.destroy();
    assert.equal(mounts[0].destroys, 1, "failed moveBefore falls back to realDestroy");
    assert.equal(c1.counts.detached, 1, "controller rich-editor attachment is detached cleanly without leaking");
    assert.equal(hasParkedOfficeEditor(c1.identity, "rev-atom", false), false);
  } finally {
    HTMLElement.prototype.moveBefore = origMoveBefore;
  }
});
