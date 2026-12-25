// Tests for apps/desktop/main/windows/dictation.js: the shortcuts, the box that
// leaves the keyboard alone, where the finished text goes, and what is refused.

const assert = require("node:assert/strict");
const path = require("node:path");
const { createDictation } = require("../../main/windows/dictation");

const settle = () => new Promise((resolve) => setImmediate(resolve));

function setup({ platform = "win32", target, answer = { inserted: true, reason: "" }, copied = "", held = null,
  taken = [], broken = false } = {}) {
  const handlers = new Map();
  const listeners = new Map();
  const shortcuts = new Map();
  const posted = [];
  const log = [];
  const said = [];
  const pages = [];
  let clipboard = copied;
  let clock = 10_000;
  let win = null;
  class Win {
    constructor(options) {
      this.options = options;
      this.sent = [];
      this.webContents = { send: (...message) => this.sent.push(message), getZoomFactor: () => 1 };
      win = this;
    }
    // The page asks for its run as soon as it is there.
    loadURL(url) {
      this.url = url;
      if (broken) return Promise.reject(new Error("refused"));
      this.current = handlers.get("dictation:current")({ sender: this.webContents });
      return Promise.resolve();
    }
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
      register: (accelerator, fn) => {
        if (taken.includes(accelerator)) return false;
        shortcuts.set(accelerator, fn);
        return true;
      },
      unregister: (accelerator) => shortcuts.delete(accelerator),
    },
    screen: {
      getCursorScreenPoint: () => ({ x: 0, y: 0 }),
      getDisplayNearestPoint: () => ({ workArea: { x: 0, y: 0, width: 1000, height: 800 } }),
    },
    clipboard: { readText: () => clipboard, writeText: (text) => { clipboard = text; } },
    path,
    uiOrigin: () => "http://127.0.0.1:18200",
    notify: (message, page) => said.push(page ? `${message} [${page}]` : message),
    openSettings: (page) => pages.push(page),
    now: () => clock,
    fetchJson: async (route, timeout) => {
      if (route.startsWith("/api/dictation/held")) {
        log.push(`${route.split("?")[1]} ${timeout}`);
        return held?.();
      }
      assert.equal(route, "/api/dictation/target");
      if (target === null) return { target: null };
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
    dictation, posted, log, shortcuts, said, pages,
    appStarts: () => listeners.get("quick-entry:listening")(),
    settings: (page, sender = win.webContents) => listeners.get("dictation:settings")({ sender }, page),
    wait: (ms) => { clock += ms; },
    window: () => win,
    clipboard: () => clipboard,
    run: () => win.sent.filter(([channel, run]) => channel === "dictation:run" && run).at(-1)[1],
    insert: (text, id, keep) => handlers.get("dictation:insert")(
      { sender: win.webContents }, { text, keep, id: id ?? win.sent.filter(([channel, run]) => channel === "dictation:run" && run).at(-1)[1].id }),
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
  assert.deepEqual(box.run(), { id: 1, mode: "dictate", app: "Notepad", selection: "", copied: false, typed: false, refused: "" });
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

  // From the toolbar for selected text: what it has read is used as it is, and the microphone waits for its button.
  box = setup({ target: { selection: "read again" } });
  await box.dictation.rewrite({ window: 7, app: "Word", selection: "given" });
  assert.deepEqual([box.run().selection, box.run().app, box.run().typed], ["given", "Word", true]);
  assert.equal(await box.insert("new"), null);
  assert.equal(box.posted[0][1].window, 7);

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

  // The Worker writes on every system; where it cannot, it says so and the text is copied.
  box = setup({ platform: "darwin" });
  await box.dictation.press("dictate");
  assert.equal(await box.insert("hello"), null);
  assert.equal(box.posted.length, 1);
  box = setup({ platform: "linux", target: null, answer: { inserted: false, reason: "unsupported" } });
  await box.dictation.press("dictate");
  assert.equal(box.run().app, "");
  assert.equal(await box.insert("hello"), "unsupported");
  assert.equal(box.clipboard(), "hello");
  box.dictation.close();

  // Text that was written although a phrase is missing leaves the box open for the reason.
  box = setup();
  await box.dictation.press("dictate");
  assert.equal(await box.insert("hello", undefined, true), "written");
  assert.equal(box.clipboard(), "");
  assert.notDeepEqual(box.closed(), ["dictation:run", null]);
  box.dictation.close();

  // Esc discards a dictation while it records, and belongs to the other programs again afterwards.
  box = setup();
  await box.dictation.press("dictate");
  box.shortcuts.get("Escape")();
  assert.deepEqual(box.closed(), ["dictation:run", null]);
  assert.equal(box.shortcuts.has("Escape"), false);
  await box.dictation.press("rewrite");
  assert.equal(box.shortcuts.has("Escape"), false, "the rewrite box has the keyboard itself");
  box.dictation.close();

  // Held while speaking: releasing the shortcut ends the recording, and the key's repeats are no second press.
  const answers = [];
  const next = () => new Promise((resolve) => answers.push(resolve));
  box = setup({ held: next });
  box.dictation.registerShortcuts({ dictate: "CmdOrCtrl+Alt+D" });
  const press = box.shortcuts.get("CmdOrCtrl+Alt+D");
  press();
  await settle(); await settle(); await settle();
  assert.ok(box.log.includes("key=D 20000"));
  const finished = () => box.window().sent.filter(([channel]) => channel === "dictation:finish").length;
  press();
  answers.shift()({ known: true, down: true, seconds: 15 });
  await settle();
  press();
  assert.equal(finished(), 0);
  box.wait(16_000);
  answers.shift()({ known: true, down: false, seconds: 1 });
  await settle();
  assert.equal(finished(), 1);
  box.dictation.close();

  // A short press starts the recording; the next one ends it.
  press();
  await settle(); await settle(); await settle();
  box.wait(100);
  answers.shift()({ known: true, down: false, seconds: 0.1 });
  await settle();
  assert.equal(finished(), 1);
  press();
  assert.equal(finished(), 2);
  box.dictation.close();

  // Where the key cannot be watched, presses in quick succession are the key repeating.
  box = setup({ held: async () => ({ known: false }) });
  box.dictation.registerShortcuts({ dictate: "F9" });
  box.shortcuts.get("F9")();
  await settle(); await settle(); await settle();
  box.wait(30);
  box.shortcuts.get("F9")();
  assert.notDeepEqual(box.window().sent.at(-1), ["dictation:finish"]);
  box.wait(800);
  box.shortcuts.get("F9")();
  assert.deepEqual(box.window().sent.at(-1), ["dictation:finish"]);
  box.dictation.close();

  // What cannot be shown in the box is said in a notification: no page, and a shortcut another program holds.
  box = setup({ broken: true });
  await box.dictation.press("dictate");
  assert.match(box.said[0], /does not answer/);
  box = setup({ taken: ["F9"] });
  box.dictation.registerShortcuts({ dictate: "F9" });
  box.dictation.registerShortcuts({ dictate: "F9" });
  assert.equal(box.said.length, 1);
  assert.match(box.said[0], /Another program uses F9.*\[keyboard\]$/);

  // With a shortcut set, the box is loaded before the first press, once the App's page runs; without one it is not.
  box = setup();
  box.appStarts();
  await settle();
  assert.equal(box.window(), null);
  box.dictation.registerShortcuts({ dictate: "F9" });
  await settle(); await settle();
  assert.match(box.window().url, /dictation$/);
  assert.deepEqual(box.log, [], "nothing is shown");
  await box.dictation.press("dictate");
  assert.equal(box.run().app, "Notepad");
  box.dictation.close();

  // The box closes and the App shows the settings page it names; a page of another window may not ask.
  box = setup();
  await box.dictation.press("dictate");
  box.settings("voice", {});
  box.settings("../x");
  assert.deepEqual(box.pages, []);
  box.settings("features");
  assert.deepEqual(box.pages, ["features"]);
  assert.deepEqual(box.closed(), ["dictation:run", null]);

  console.log("dictation: ok");
}

main().catch((error) => { console.error(error); process.exit(1); });
