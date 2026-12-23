// Tests for apps/desktop/main/windows/dictation.js: the shortcuts, the box that
// leaves the keyboard alone, where the finished text goes, and what is refused.

const assert = require("node:assert/strict");
const path = require("node:path");
const { createDictation } = require("../../main/windows/dictation");

function setup({ platform = "win32", target, answer = { inserted: true, reason: "" }, copied = "" } = {}) {
  const handlers = new Map();
  const listeners = new Map();
  const shortcuts = new Map();
  const posted = [];
  const log = [];
  let clipboard = copied;
  let win = null;
  class Win {
    constructor(options) {
      this.options = options;
      this.sent = [];
      this.webContents = { send: (...message) => this.sent.push(message), getZoomFactor: () => 1 };
      win = this;
    }
    loadURL(url) { this.url = url; return Promise.resolve(); }
    setBounds(bounds) { this.bounds = bounds; }
    setFocusable(value) { this.focusable = value; }
    setAlwaysOnTop() {} setSkipTaskbar() {} setMenuBarVisibility() {} on() {}
    show() { log.push("show"); }
    showInactive() { log.push("showInactive"); }
    focus() { log.push("focus"); }
    hide() { log.push("hide"); }
    isDestroyed() { return false; }
  }
  const dictation = createDictation({
    app: { on() {} },
    BrowserWindow: Win,
    ipcMain: { handle: (channel, fn) => handlers.set(channel, fn), on: (channel, fn) => listeners.set(channel, fn) },
    globalShortcut: {
      register: (accelerator, fn) => { shortcuts.set(accelerator, fn); return true; },
      unregister: (accelerator) => shortcuts.delete(accelerator),
    },
    screen: {
      getCursorScreenPoint: () => ({ x: 0, y: 0 }),
      getDisplayNearestPoint: () => ({ workArea: { x: 0, y: 0, width: 1000, height: 800 } }),
    },
    clipboard: { readText: () => clipboard, writeText: (text) => { clipboard = text; } },
    path,
    uiOrigin: () => "http://127.0.0.1:18200",
    fetchJson: async (route) => {
      assert.equal(route, "/api/dictation/target");
      return { target: { window: 42, app: "Notepad", selection: "", selection_too_long: false, refused: "", ...target } };
    },
    postJson: async (route, payload) => {
      log.push("insert");
      posted.push([route, payload]);
      return answer;
    },
    platform,
  });
  return {
    dictation, posted, log, shortcuts,
    window: () => win,
    clipboard: () => clipboard,
    run: () => win.sent.filter(([channel, run]) => channel === "dictation:run" && run).at(-1)[1],
    insert: (text, id) => handlers.get("dictation:insert")(
      { sender: win.webContents }, { text, id: id ?? win.sent.filter(([channel, run]) => channel === "dictation:run" && run).at(-1)[1].id }),
    stranger: () => handlers.get("dictation:insert")({ sender: {} }, { text: "x", id: 1 }),
    closed: () => win.sent.at(-1),
  };
}

async function main() {
  // Off until the person sets a key; a changed key replaces the old one.
  let box = setup();
  assert.equal(box.dictation.registerShortcuts({ dictate: undefined, rewrite: undefined }), 0);
  assert.equal(box.shortcuts.size, 0);
  assert.equal(box.dictation.registerShortcuts({ dictate: "CmdOrCtrl+Alt+D", rewrite: "CmdOrCtrl+Alt+E" }), 2);
  assert.equal(box.dictation.registerShortcuts({ dictate: "F9" }), 1);
  assert.deepEqual([...box.shortcuts.keys()], ["F9"]);

  // Dictating: the box never takes the keyboard, and the text goes where the cursor is.
  await box.dictation.press("dictate");
  assert.deepEqual(box.run(), { id: 1, mode: "dictate", app: "Notepad", selection: "", copied: false, refused: "" });
  assert.equal(box.window().url, "http://127.0.0.1:18200/menu-overlay/dictation");
  assert.equal(box.window().focusable, false);
  assert.deepEqual(box.log, ["showInactive"]);
  await box.dictation.press("dictate");
  assert.deepEqual(box.window().sent.at(-1), ["dictation:finish"], "the shortcut again ends the recording");
  assert.equal(await box.stranger(), null);
  assert.equal(await box.insert("hello", 99), null, "the text of an earlier run is dropped");
  assert.deepEqual(box.posted, []);
  assert.equal(await box.insert("hello"), null);
  assert.deepEqual(box.posted, [["/api/dictation/insert", { text: "hello" }]]);
  assert.deepEqual(box.closed(), ["dictation:run", null]);
  assert.equal(box.log.at(-1), "hide");

  // Text the Worker could not write is on the clipboard, and the box says why.
  box = setup({ answer: { inserted: false, reason: "not-text" }, copied: "before" });
  await box.dictation.press("dictate");
  assert.equal(await box.insert("hello"), "not-text");
  assert.equal(box.clipboard(), "hello");
  assert.equal(box.log.at(-1), "showInactive");
  box.dictation.close();

  // A password field and an elevated program are refused before anything is recorded.
  for (const refused of ["password", "elevated"]) {
    box = setup({ target: { refused } });
    await box.dictation.press("rewrite");
    assert.equal(box.run().refused, refused);
    assert.equal(box.window().focusable, false);
    assert.equal(await box.insert("hello"), null);
    assert.deepEqual(box.posted, []);
    box.dictation.close();
  }

  // Rewriting: the box is typed into, hides before the text is written, and names what it replaces.
  box = setup({ target: { selection: "old text\n" }, copied: "secret" });
  await box.dictation.press("rewrite");
  assert.equal(box.run().selection, "old text\n");
  assert.equal(box.window().focusable, true);
  assert.deepEqual(box.log, ["show", "focus"]);
  assert.equal(await box.insert("new text\n"), null);
  assert.deepEqual(box.posted, [["/api/dictation/insert",
    { text: "new text\n", window: 42, selection: "old text\n", paste: true }]]);
  assert.deepEqual(box.log.slice(2, 4), ["hide", "insert"]);

  // Without a reported selection the copied text stands in, and the result is copied, not written.
  box = setup({ copied: "copied text" });
  await box.dictation.press("rewrite");
  assert.equal(box.run().selection, "copied text");
  assert.equal(box.run().copied, true);
  assert.equal(await box.insert("better text"), "copied");
  assert.equal(box.clipboard(), "better text");
  assert.deepEqual(box.posted, []);
  box.dictation.close();

  box = setup({ target: { selection_too_long: true }, copied: "copied text" });
  await box.dictation.press("rewrite");
  assert.equal(box.run().refused, "too-long");
  box.dictation.close();

  box = setup();
  await box.dictation.press("rewrite");
  assert.equal(box.run().refused, "no-selection");
  box.dictation.close();

  // Other systems type nothing: the Worker is not asked and the text is copied.
  box = setup({ platform: "darwin" });
  await box.dictation.press("dictate");
  assert.equal(box.run().app, "");
  assert.equal(await box.insert("hello"), "copied");
  assert.equal(box.clipboard(), "hello");
  assert.deepEqual(box.posted, []);
  box.dictation.close();

  console.log("dictation: ok");
}

main().catch((error) => { console.error(error); process.exit(1); });
