// Safe, allowlisted ONLYOFFICE live AI commands: selection.js + frontend bridge tests.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import vm from "node:vm";
import { installLoader } from "../../_support/load.mjs";

installLoader();
const {
  ACTIVE_OFFICE_EDITORS_SYMBOL,
  OFFICE_LIVE_PLUGIN_GUID,
  executeOfficeLiveCommand,
  getLiveOfficeEditor,
  handleOfficeLiveCommandFrame,
  installOfficeLiveCommandBridge,
  listLiveOfficeEditors,
  registerLiveOfficeEditor,
  syncLiveOfficeEditors,
  validateOfficeLiveCommand,
} = await import("../../../lib/documents/office-live-commands.ts");

const SOURCE = readFileSync(
  new URL("../../../../../openprogram/programs/applications/office_editor/selection/selection.js", import.meta.url),
  "utf8",
);
const PROTOCOL = "onlyoffice-browser-plugin/v1";
const ORIGIN = "http://host-live.office.localhost:1";

function mountPlugin(content) {
  const posted = [];
  const listeners = {};
  const top = { get location() { throw new Error("another origin"); } };
  top.parent = top;
  const host = {
    location: { origin: ORIGIN },
    parent: top,
    postMessage: (message, origin) => posted.push({ message, origin }),
  };
  const editor = {
    ...content,
    location: { origin: ORIGIN },
    parent: host,
    document: { addEventListener: () => {} },
  };
  const window = {
    location: { origin: ORIGIN },
    parent: editor,
    addEventListener: (type, listener) => { listeners[type] = listener; },
  };
  vm.runInNewContext(SOURCE, { window, setTimeout, Date, Math, Promise });
  const [{ message: ready }] = posted.splice(0);
  assert.equal(ready.type, "READY");

  let nextId = 1;
  return {
    async invoke(payload) {
      const requestId = `req-${nextId++}`;
      listeners.message({
        source: host,
        origin: ORIGIN,
        data: {
          protocol: PROTOCOL,
          type: "INVOKE",
          pluginInstanceId: ready.pluginInstanceId,
          requestId,
          payload,
        },
      });
      for (let i = 0; i < 60 && !posted.length; i++) {
        await new Promise((resolve) => setTimeout(resolve, 5));
      }
      assert.ok(posted.length > 0, "plugin did not post RESULT");
      const { message } = posted.shift();
      assert.equal(message.requestId, requestId);
      return JSON.parse(JSON.stringify(message));
    },
  };
}

function makeMockWordEditor() {
  const events = [];
  let trackRevisions = false;
  const comments = [];
  const makePara = (initial = "") => {
    const state = { text: initial, bold: false, italic: false };
    return {
      _state: state,
      AddText(t) { state.text += t; },
      GetText() { return state.text; },
      SetBold(v) { state.bold = v; },
      SetItalic(v) { state.italic = v; },
      InsertParagraph(p, pos) {
        const idx = paras.indexOf(this);
        paras.splice(pos === "before" ? idx : idx + 1, 0, p);
      },
      AddComment(t, author) { comments.push({ target: "paragraph", text: t, author }); return true; },
    };
  };
  const paras = [makePara("First paragraph"), makePara("Second paragraph with target")];
  let selectedRange = {
    GetText: () => "target",
    AddText: (t) => { paras[1]._state.text += t; },
    Delete: () => {},
    AddComment: (t, author) => { comments.push({ target: "selection", text: t, author }); return true; },
    GetAllParagraphs: () => [paras[1]],
  };
  const nativeApi = {
    isLongAction: () => false,
    canRunBuilderScript: () => { events.push("canRun"); return true; },
    _beforeEvalCommand: () => { events.push("before"); },
    _afterEvalCommand: (cb) => { events.push("after"); cb(); },
    onEndBuilderScript: (cb) => { events.push("end"); cb(true); },
    pluginMethod_GetSelectedText: () => (selectedRange ? "target" : ""),
    pluginMethod_GetSelectionType: () => (selectedRange ? "text" : "none"),
  };
  return {
    events,
    paras,
    comments,
    clearSelection: () => { selectedRange = null; },
    editor: {
      Asc: { editor: nativeApi },
      AscBuilder: {
        Word: {
          Api: {
            CreateParagraph: () => makePara(""),
            ReplaceTextSmart: (lines) => {
              if (!selectedRange) return false;
              paras[1]._state.text = paras[1]._state.text.replace("target", lines.join("\n"));
              return true;
            },
            GetDocument: () => ({
              GetAllParagraphs: () => paras,
              GetCurrentParagraph: () => paras[1],
              GetRangeBySelect: () => selectedRange,
              Push: (p) => { paras.push(p); },
              Search: (needle) => paras
                .filter((p) => p._state.text.includes(needle))
                .map(() => ({
                  AddComment: (t, author) => { comments.push({ target: "match", text: t, author }); return true; },
                })),
              SearchAndReplace: ({ searchString, replaceString }) => {
                for (const p of paras) p._state.text = p._state.text.replaceAll(searchString, replaceString);
              },
              AddComment: (t, author) => { comments.push({ target: "document", text: t, author }); return true; },
              SetTrackRevisions: (v) => { trackRevisions = Boolean(v); return true; },
              IsTrackRevisions: () => trackRevisions,
            }),
          },
        },
      },
    },
  };
}

test("selection.js: Word commands run inside native builder transaction and support read_snapshot when readonly", async () => {
  const mock = makeMockWordEditor();
  const plug = mountPlugin(mock.editor);

  // Read-only inspection succeeds even when editable === false.
  const snap = await plug.invoke({ editor: "word", editable: false, command: { op: "read_snapshot", params: {} } });
  assert.equal(snap.ok, true);
  assert.equal(snap.result.paragraph_count, 2);
  assert.deepEqual(mock.events, [], "read_snapshot must not start a mutating transaction");

  // Mutating command rejected when editable === false.
  const ro = await plug.invoke({
    editor: "word",
    editable: false,
    command: { op: "insert_paragraph", params: { text: "Nope" } },
  });
  assert.equal(ro.ok, true);
  assert.equal(ro.result.applied, false);
  assert.equal(ro.result.reason, "readonly");

  // set_track_changes + insert_paragraph + search_replace + add_comment + replace_selection.
  const tc = await plug.invoke({
    editor: "word",
    editable: true,
    command: { op: "set_track_changes", params: { enabled: true } },
  });
  assert.equal(tc.result.enabled, true);
  assert.deepEqual(mock.events, ["canRun", "before", "after", "end"]);

  const ins = await plug.invoke({
    editor: "word",
    editable: true,
    command: { op: "insert_paragraph", params: { text: "Summary line", position: "end", bold: true } },
  });
  assert.equal(ins.result.applied, true);
  assert.equal(ins.result.paragraph_count, 3);
  assert.equal(mock.paras[2]._state.bold, true);

  const repl = await plug.invoke({
    editor: "word",
    editable: true,
    command: { op: "replace_selection", params: { text: "updated" } },
  });
  assert.equal(repl.result.applied, true);
  assert.ok(mock.paras[1]._state.text.includes("updated"));

  const sr = await plug.invoke({
    editor: "word",
    editable: true,
    command: { op: "search_replace", params: { search: "First", replace: "Opening" } },
  });
  assert.equal(sr.result.replacements, 1);
  assert.equal(mock.paras[0]._state.text, "Opening paragraph");

  const cmt = await plug.invoke({
    editor: "word",
    editable: true,
    command: { op: "add_comment", params: { text: "Looks good", match: "Summary" } },
  });
  assert.equal(cmt.result.applied, true);
  assert.equal(cmt.result.target, "match");
  assert.equal(mock.comments[0].author, "OpenProgram");
});

test("selection.js: Excel commands set values, recalculate formulas, format, comment, and reject bad A1 refs", async () => {
  const cells = new Map();
  let recalcCount = 0;
  let cellEditMode = false;
  let closeRefused = false;
  const comments = [];
  const formatting = [];

  const getRange = (ref) => ({
    SetValue(val) {
      cells.set(ref, val);
      return true;
    },
    GetValue() {
      const v = cells.get(ref);
      if (v === "=SUM(A1:A2)") return 30;
      return v ?? null;
    },
    GetText() {
      const v = this.GetValue();
      return v === null ? "" : String(v);
    },
    GetFormula() {
      return String(cells.get(ref) ?? "");
    },
    SetBold(b) { formatting.push({ ref, bold: b }); },
    SetItalic(i) { formatting.push({ ref, italic: i }); },
    SetNumberFormat(fmt) { formatting.push({ ref, fmt }); },
    AddComment(t, author) { comments.push({ ref, t, author }); return true; },
  });

  const plug = mountPlugin({
    Asc: {
      editor: {
        asc_getCellEditMode: () => cellEditMode,
        asc_closeCellEditor: () => !closeRefused,
      },
    },
    AscBuilder: {
      Cell: {
        Api: {
          GetActiveSheet: () => ({ GetName: () => "Sheet1", GetRange: getRange }),
          GetSheet: (name) => (name === "Sheet1" ? { GetName: () => "Sheet1", GetRange: getRange } : null),
          RecalculateAllFormulas: () => { recalcCount++; },
        },
      },
    },
  });

  const wrote = await plug.invoke({
    editor: "cell",
    editable: true,
    command: { op: "set_range_values", params: { range: "A1:A2", values: [[10], [20]] } },
  });
  assert.equal(wrote.ok, true);
  assert.equal(wrote.result.applied, true);
  assert.equal(recalcCount, 1);

  const formula = await plug.invoke({
    editor: "cell",
    editable: true,
    command: { op: "set_formula", params: { cell: "A3", formula: "SUM(A1:A2)" } },
  });
  assert.equal(formula.ok, true);
  assert.equal(formula.result.formula, "=SUM(A1:A2)");
  assert.equal(formula.result.value, 30);
  assert.equal(formula.result.text, "30");

  const fmt = await plug.invoke({
    editor: "cell",
    editable: true,
    command: { op: "format_range", params: { range: "A3", bold: true, number_format: "#,##0" } },
  });
  assert.equal(fmt.result.applied, true);
  assert.equal(formatting.length, 2);

  const cmt = await plug.invoke({
    editor: "cell",
    editable: true,
    command: { op: "add_comment", params: { cell: "A3", text: "Auto-total" } },
  });
  assert.equal(cmt.result.applied, true);
  assert.equal(comments.length, 1);

  // Busy cell editor check.
  cellEditMode = true;
  closeRefused = true;
  const busy = await plug.invoke({
    editor: "cell",
    editable: true,
    command: { op: "set_formula", params: { cell: "A3", formula: "=1+1" } },
  });
  assert.equal(busy.result.busy, true);
  cellEditMode = false;
  closeRefused = false;

  // Reject malformed A1 range & unknown operations (no eval!).
  const badRange = await plug.invoke({
    editor: "cell",
    editable: true,
    command: { op: "read_range", params: { range: "A1; alert(1)" } },
  });
  assert.equal(badRange.ok, false);
  const badOp = await plug.invoke({
    editor: "cell",
    editable: true,
    command: { op: "eval", params: { code: "1+1" } },
  });
  assert.equal(badOp.ok, false);
});

test("selection.js: PowerPoint commands add slides, add text boxes, update text, and replace selected text", async () => {
  const makePara = (initial = "") => {
    const state = { text: initial };
    return {
      _state: state,
      AddText(t) { state.text += t; },
      GetText() { return state.text; },
      RemoveAllElements() { state.text = ""; },
    };
  };
  const makeShape = (initialText = "") => {
    const paras = initialText ? [makePara(initialText)] : [];
    const content = {
      GetAllParagraphs: () => paras,
      GetCurrentParagraph: () => paras[0] ?? null,
      RemoveAllElements: () => { paras.length = 0; },
      Push: (p) => { paras.push(p); },
    };
    return {
      SetPosition: () => {},
      GetDocContent: () => content,
      GetContent: () => content,
    };
  };
  const makeSlide = (shapes = []) => ({
    _shapes: shapes,
    GetAllShapes: () => shapes,
    AddObject: (s) => { shapes.push(s); },
  });

  const slides = [makeSlide([makeShape("Intro Title")])];
  const plug = mountPlugin({
    Asc: { editor: {} },
    AscBuilder: {
      Slide: {
        Api: {
          CreateNoFill: () => ({}),
          CreateStroke: () => ({}),
          CreateParagraph: () => makePara(""),
          CreateShape: () => makeShape(""),
          CreateSlide: () => makeSlide([]),
          GetSelection: () => ({ GetShapes: () => [slides[0]._shapes[0]] }),
          GetPresentation: () => ({
            GetSlidesCount: () => slides.length,
            GetCurSlideIndex: () => 0,
            GetSlideByIndex: (i) => slides[i] ?? null,
            GetCurrentSlide: () => slides[0],
            AddSlide: (s, idx) => { slides.splice(idx, 0, s); },
          }),
        },
      },
    },
  });

  const added = await plug.invoke({
    editor: "slide",
    editable: true,
    command: { op: "add_slide", params: { title: "Agenda", body: "Line 1\nLine 2" } },
  });
  assert.equal(added.ok, true);
  assert.equal(added.result.slide_count, 2);

  const box = await plug.invoke({
    editor: "slide",
    editable: true,
    command: { op: "add_text_box", params: { text: "Footnote", slide: 2 } },
  });
  assert.equal(box.result.shape_count, 3);

  const updated = await plug.invoke({
    editor: "slide",
    editable: true,
    command: { op: "update_slide_text", params: { slide: 2, shape_index: 0, text: "Revised Agenda" } },
  });
  assert.equal(updated.result.applied, true);

  const replaced = await plug.invoke({
    editor: "slide",
    editable: true,
    command: { op: "replace_selected_text", params: { text: "Updated Intro" } },
  });
  assert.equal(replaced.result.applied, true);

  const snap = await plug.invoke({
    editor: "slide",
    editable: false,
    command: { op: "read_slides", params: {} },
  });
  assert.equal(snap.result.slide_count, 2);
  assert.equal(snap.result.slides[0].shapes[0].text, "Updated Intro");
  assert.equal(snap.result.slides[1].shapes[0].text, "Revised Agenda");
  assert.equal(snap.result.slides[1].shapes[2].text, "Footnote");
});

test("office-live-commands.ts: validation, flush on save, O1 global registry hook, and WS frame dispatch", async () => {
  assert.throws(() => validateOfficeLiveCommand("word", { op: "eval", params: {} }), /Unsupported live command/);
  assert.throws(() => validateOfficeLiveCommand("word", { op: "insert_text", params: { text: "hi", bogus: 1 } }), /Unexpected parameter/);
  assert.throws(() => validateOfficeLiveCommand("cell", { op: "set_formula", params: { cell: "BAD!", formula: "=1" } }), /A1 cell/);

  let flushed = 0;
  const invoked = [];
  const unregister = registerLiveOfficeEditor({
    identity: { kind: "project", projectId: "p1", path: "notes.docx" },
    identityKey: "project:p1:notes.docx",
    fileName: "notes.docx",
    kind: "word",
    pluginGuid: OFFICE_LIVE_PLUGIN_GUID,
    isEditable: () => true,
    invokePlugin: async (payload) => {
      invoked.push(payload);
      return { applied: true, op: "insert_paragraph", paragraph_count: 4 };
    },
    flush: async () => { flushed++; },
  });

  try {
    const sent = [];
    const fakeSocket = { readyState: 1, send: (data) => sent.push(JSON.parse(data)) };
    globalThis.WebSocket = { OPEN: 1 };

    syncLiveOfficeEditors(fakeSocket, true);
    assert.equal(sent.length, 1);
    assert.equal(sent[0].action, "office_live_register");
    assert.equal(sent[0].editors[0].identity_key, "project:p1:notes.docx");

    await handleOfficeLiveCommandFrame({
      req_id: "req-42",
      identity_key: "project:p1:notes.docx",
      kind: "word",
      command: { op: "insert_paragraph", params: { text: "Live edit" } },
      save: true,
    }, fakeSocket);

    assert.equal(flushed, 1);
    assert.equal(invoked.length, 1);
    assert.equal(sent[1].action, "office_live_result");
    assert.equal(sent[1].req_id, "req-42");
    assert.equal(sent[1].ok, true);
    assert.equal(sent[1].saved, true);

    // Claim-once req_id deduplication: a duplicate frame with the same req_id must never execute twice.
    await handleOfficeLiveCommandFrame({
      req_id: "req-42",
      identity_key: "project:p1:notes.docx",
      kind: "word",
      command: { op: "insert_paragraph", params: { text: "Live edit" } },
      save: true,
    }, fakeSocket);
    assert.equal(invoked.length, 1, "duplicate req_id must not re-invoke plugin");
    assert.equal(flushed, 1, "duplicate req_id must not re-flush");

    // Installing the bridge alongside a use-ws bootstrap listener executes one op:ws-message event exactly once.
    const listeners = new Map();
    const prevWindow = globalThis.window;
    const prevCustomEvent = globalThis.CustomEvent;
    globalThis.window = {
      addEventListener(type, fn) {
        if (!listeners.has(type)) listeners.set(type, new Set());
        listeners.get(type).add(fn);
      },
      removeEventListener(type, fn) {
        listeners.get(type)?.delete(fn);
      },
      dispatchEvent(ev) {
        for (const fn of [...(listeners.get(ev.type) ?? [])]) fn(ev);
      },
    };
    const { setSocket } = await import("../../../lib/net/ws/socket.ts");
    setSocket(fakeSocket);
    try {
      const bootstrap = (event) => {
        if (event.detail?.type !== "office.live_command") return;
        globalThis.window.removeEventListener("op:ws-message", bootstrap);
        if (installOfficeLiveCommandBridge()) {
          void handleOfficeLiveCommandFrame(event.detail.data, fakeSocket);
        }
      };
      globalThis.window.addEventListener("op:ws-message", bootstrap);
      assert.equal(installOfficeLiveCommandBridge(), true);
      assert.equal(installOfficeLiveCommandBridge(), false);

      globalThis.window.dispatchEvent({
        type: "op:ws-message",
        detail: {
          type: "office.live_command",
          data: {
            req_id: "req-single-dispatch",
            identity_key: "project:p1:notes.docx",
            kind: "word",
            command: { op: "insert_paragraph", params: { text: "Once only" } },
            save: false,
          },
        },
      });
      await new Promise((resolve) => setTimeout(resolve, 20));
      assert.equal(invoked.length, 2, "single op:ws-message must invoke plugin exactly once");
    } finally {
      setSocket(null);
      globalThis.window = prevWindow;
      globalThis.CustomEvent = prevCustomEvent;
    }

    // O1 external registry symbol merges seamlessly.
    const externalHandle = {
      identity: { kind: "project", projectId: "p1", path: "deck.pptx" },
      identityKey: "project:p1:deck.pptx",
      fileName: "deck.pptx",
      kind: "slide",
      pluginGuid: OFFICE_LIVE_PLUGIN_GUID,
      isEditable: () => false,
      invokePlugin: async () => ({ applied: true, op: "read_slides", slide_count: 1, slides: [] }),
      flush: async () => {},
    };
    globalThis[ACTIVE_OFFICE_EDITORS_SYMBOL] = {
      get: (k) => (k === externalHandle.identityKey ? externalHandle : undefined),
      list: () => [externalHandle],
      subscribe: () => () => {},
    };
    try {
      assert.equal(listLiveOfficeEditors().length, 2);
      assert.equal(getLiveOfficeEditor("project:p1:deck.pptx"), externalHandle);
      const roMutation = await executeOfficeLiveCommand(externalHandle, { op: "add_slide", params: { title: "X" } });
      assert.equal(roMutation.ok, false);
      assert.equal(roMutation.reason_code, "document_readonly");
      const roRead = await executeOfficeLiveCommand(externalHandle, { op: "read_slides" });
      assert.equal(roRead.ok, true);
    } finally {
      delete globalThis[ACTIVE_OFFICE_EDITORS_SYMBOL];
    }
  } finally {
    unregister();
  }
});
