// Tests for apps/desktop/main/windows/selection-toolbar.js: off until it is switched on, where it appears, what
// closes it, where its buttons lead, and its settings.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { DEFAULT_EXCLUDED, createSelectionToolbar, createSettings } = require("../../main/windows/selection-toolbar");

const scratch = fs.mkdtempSync(path.join(os.tmpdir(), "op-selection-"));
process.on("exit", () => fs.rmSync(scratch, { recursive: true, force: true }));
const turn = () => new Promise((resolve) => setImmediate(resolve));
const settle = async () => { for (let i = 0; i < 8; i += 1) await turn(); };
let files = 0;

function setup({ platform = "win32", stored = null, current = null, taken = [], insert = { inserted: true }, broken = false } = {}) {
  const filePath = path.join(scratch, `s${files += 1}`, "selection-toolbar.json");
  if (stored) {
    fs.mkdirSync(path.dirname(filePath));
    fs.writeFileSync(filePath, JSON.stringify(stored));
  }
  const handlers = new Map(), listeners = new Map(), shortcuts = new Map(), timers = new Map();
  const log = [], said = [], waits = [], posted = [];
  let cursor = { x: 0, y: 0 }, clipboard = "", win = null, timer = 0, hidden = 0;
  class Win {
    constructor(options) {
      this.options = options; this.sent = []; this.events = {}; this.visible = false;
      this.webContents = { send: (...message) => this.sent.push(message), getZoomFactor: () => 1 };
      win = this;
    }
    loadURL(url) {
      this.url = url;
      if (broken) return Promise.reject(new Error("refused"));
      handlers.get("selection-toolbar:current")({ sender: this.webContents });
      return Promise.resolve();
    }
    setBounds(bounds) { this.bounds = bounds; } getBounds() { return this.bounds; }
    setFocusable(value) { this.focusable = value; }
    setAlwaysOnTop() {} setSkipTaskbar() {} setMenuBarVisibility() {}
    on(name, fn) { this.events[name] = fn; }
    show() { this.visible = true; } showInactive() { this.visible = true; } hide() { this.visible = false; } focus() { this.focused = true; }
    isVisible() { return this.visible; } isDestroyed() { return false; }
  }
  const toolbar = createSelectionToolbar({
    app: { on() {} }, BrowserWindow: Win, path, platform, processId: 77, settings: createSettings({ filePath }),
    ipcMain: { handle: (channel, fn) => handlers.set(channel, fn), on: (channel, fn) => listeners.set(channel, fn) },
    globalShortcut: {
      register: (accelerator, fn) => !taken.includes(accelerator) && Boolean(shortcuts.set(accelerator, fn)),
      unregister: (accelerator) => shortcuts.delete(accelerator),
    },
    screen: {
      getCursorScreenPoint: () => cursor,
      getDisplayNearestPoint: () => ({ workArea: { x: 0, y: 0, width: 1000, height: 800 } }),
      screenToDipPoint: ({ x, y }) => ({ x: x / 2, y: y / 2 }),
    },
    clipboard: { writeText: (text) => { clipboard = text; } },
    uiOrigin: () => "http://127.0.0.1:18200",
    ownsPage: (event) => event.own === true,
    fetchJson: async (route) => { log.push(route); if (current === "down") throw new Error("refused"); return current === null ? { target: null } : current; },
    postJson: (route, payload, { signal } = {}) => {
      if (route !== "/api/selection/next") { posted.push([route, payload]); return Promise.resolve(insert); }
      return new Promise((resolve) => {
        const wait = { payload, answer: resolve, ended: false };
        signal.addEventListener("abort", () => { wait.ended = true; resolve(null); });
        waits.push(wait);
      });
    },
    rewrite: (target) => log.push(["rewrite", target]), ask: (context) => log.push(["ask", context]),
    openSettings: (page) => log.push(["settings", page]),
    notify: (message, page) => said.push(page ? `${message} [${page}]` : message),
    onHidden: () => { hidden += 1; },
    onChange: (now) => log.push(["changed", now.enabled]),
    setTimeout: (fn, ms) => { timers.set(timer += 1, { fn, ms }); return timer; }, clearTimeout: (id) => timers.delete(id),
  });
  const page = () => ({ sender: win.webContents });
  return {
    toolbar, filePath, handlers, shortcuts, log, said, waits, posted,
    win: () => win, hidden: () => hidden, clipboard: () => clipboard, move: (x, y) => { cursor = { x, y }; },
    listen: async () => { listeners.get("quick-entry:listening")({}); await settle(); },
    selected: async (over = {}) => {
      waits.at(-1).answer({ event: "selected", window: 9, app: "Word", selection: "bonjour", start: [100, 100], end: [400, 300], ...over });
      await settle();
    },
    run: () => win.sent.filter(([channel]) => channel === "selection-toolbar:run").at(-1)?.[1],
    draws: (id, width = 300, height = 40) => listeners.get("selection-toolbar:resize")(page(), id, { width, height }),
    act: (id, action) => listeners.get("selection-toolbar:act")(page(), id, action),
    hover: (over) => listeners.get("selection-toolbar:hover")(page(), over),
    call: (channel, ...args) => handlers.get(channel)(...args),
    page, expire: (ms) => { for (const [id, one] of [...timers]) if (one.ms === ms) { timers.delete(id); one.fn(); } },
  };
}

async function offUntilSwitchedOn() {
  const s = setup();
  assert.deepEqual(s.toolbar.settings(), { enabled: false, excluded: [...DEFAULT_EXCLUDED], translateTo: "" });
  await s.listen();
  assert.equal(s.waits.length, 0, "the mouse is not watched");
  assert.equal(s.win(), null, "no window is made");
  assert.equal(s.call("selection-toolbar:settings", {}, { enabled: true }), null, "only the App's own pages change it");
  s.call("selection-toolbar:settings", { own: true }, { enabled: true });
  await settle();
  assert.deepEqual(s.waits[0].payload, { press: false, exclude_pid: 77, excluded: [...DEFAULT_EXCLUDED] });
  assert.equal(createSettings({ filePath: s.filePath }).get().enabled, true, "kept for the next start");
  s.toolbar.set({ enabled: false });
  assert.equal(s.waits[0].ended, true);
  await settle();
  assert.equal(s.waits.length, 1);
}

async function appearsBesideTheSelection() {
  const s = setup({ stored: { enabled: true, excluded: ["vim", " Vim ", ""] } });
  assert.deepEqual(s.toolbar.settings().excluded, ["vim"]);
  assert.equal(s.waits.length, 0, "not before a page of the App listens");
  await s.listen();
  await s.selected();
  const { id, ...run } = s.run();
  assert.deepEqual(run, { app: "Word", selection: "bonjour", keyboard: false, translateTo: "" });
  assert.equal(s.win().visible, false, "shown once it is drawn");
  s.draws(id);
  assert.equal(s.win().visible, true);
  assert.equal(s.win().focused, undefined);
  assert.equal(s.win().focusable, false, "the program keeps the keyboard");
  // 400,300 are the system's pixels at a scale of 200 %.
  assert.deepEqual(s.win().bounds, { x: 160, y: 140, width: 348, height: 88 });
  assert.equal(s.waits.at(-1).payload.press, true);

  s.move(200, 180);
  s.waits.at(-1).answer({ event: "press" });
  await settle();
  assert.equal(s.win().visible, true, "a press on its own buttons");
  s.move(900, 700);
  s.waits.at(-1).answer({ event: "press" });
  await settle();
  assert.equal(s.win().visible, false, "a press elsewhere closes it");
  assert.equal(s.run(), null);

  await s.selected();
  s.draws(s.run().id);
  s.waits.at(-1).answer({ event: "left" });
  await settle();
  assert.equal(s.win().visible, false, "another program in front closes it");

  await s.selected({ end: [1990, 1590] });
  s.draws(s.run().id);
  assert.deepEqual(s.win().bounds, { x: 676, y: 717, width: 348, height: 88 }, "above the text at the screen's end");
  s.hover(true);
  s.expire(10_000);
  assert.equal(s.win().visible, true);
  s.hover(false);
  s.expire(10_000);
  assert.equal(s.win().visible, false, "it goes by itself");
}

async function answersStay() {
  const s = setup({ stored: { enabled: true } });
  await s.listen();
  await s.selected();
  const first = s.run().id;
  s.draws(first);
  s.act(first, "answer");
  assert.ok(s.shortcuts.has("Escape"));
  await s.selected({ selection: "other" });
  assert.equal(s.run().id, first, "text selected meanwhile does not end the request");
  s.act(first, "answered");
  // The answer is at 160,140 and 300 wide; the program behind it still has its selection, at twice these pixels.
  await s.selected({ start: [400, 340], end: [900, 900] });
  assert.equal(s.run().id, first, "text marked in the answer itself");
  await s.selected({ start: [10, 10], end: [400, 340] });
  assert.equal(s.run().id, first, "the answer dragged to another place");
  s.waits.at(-1).answer({ event: "left" });
  await settle();
  assert.equal(s.win().visible, true, "it stays when another program comes to the front");
  s.win().events["will-move"]();
  s.win().bounds = { x: 20, y: 30, width: 348, height: 88 };
  s.draws(first, 420, 300);
  assert.deepEqual(s.win().bounds, { x: 20, y: 30, width: 468, height: 348 }, "it grows where the user put it");
  s.shortcuts.get("Escape")();
  assert.equal(s.win().visible, false);
  assert.equal(s.shortcuts.has("Escape"), false, "the key is given back");
}

async function buttonsLeadOn() {
  const s = setup({ stored: { enabled: true, excluded: [] } });
  await s.listen();
  const press = async (action) => { await s.selected(); s.draws(s.run().id); s.act(s.run().id, action); await settle(); return s.log.at(-1); };
  assert.deepEqual(await press("rewrite"), ["rewrite", { window: 9, app: "Word", selection: "bonjour" }]);
  assert.deepEqual(await press("ask"), ["ask", { appName: "Word", selection: "bonjour", windowId: 9 }]);
  assert.deepEqual(await press("settings"), ["settings", "general"]);
  assert.equal(s.hidden(), 0, "another window follows");
  await press("exclude");
  assert.equal(s.hidden(), 1);
  assert.deepEqual(s.waits.at(-1).payload.excluded, ["Word"], "in force at once");
  assert.deepEqual(await press("disable"), ["changed", false]);
  assert.equal(s.toolbar.settings().enabled, false);

  for (const [insert, reason, visible] of [[{ inserted: true }, null, false], [{ inserted: false, reason: "not-pasted" }, "not-pasted", true], [null, "copied", true]]) {
    const r = setup({ stored: { enabled: true }, insert });
    await r.listen();
    await r.selected();
    r.draws(r.run().id);
    assert.equal(await r.call("selection-toolbar:replace", {}, r.run().id, "x"), null, "only its own page");
    assert.equal(await r.call("selection-toolbar:replace", r.page(), r.run().id, "hello"), reason);
    assert.deepEqual(r.posted, [["/api/dictation/insert", { text: "hello", window: 9, selection: "bonjour", paste: true }]]);
    assert.equal(r.win().visible, visible);
    assert.equal(r.clipboard(), reason ? "hello" : "", "what was not written is on the clipboard");
  }
}

async function opensWithTheKeyboard() {
  const s = setup({ current: { target: { window: 5, app: "Notes", selection: "text" } } });
  assert.equal(s.toolbar.registerShortcut("Alt+T"), true);
  await s.listen();
  s.move(300, 200);
  s.shortcuts.get("Alt+T")();
  await settle();
  assert.equal(s.log[0], "/api/selection/current?exclude_pid=77");
  s.draws(s.run().id);
  assert.equal(s.run().keyboard, true);
  assert.equal(s.win().focused, true, "also while the toolbar is off");
  s.win().events.blur();
  assert.equal(s.win().visible, false);
  assert.equal(s.toolbar.registerShortcut(null), false);
  assert.equal(s.shortcuts.size, 0);

  for (const [reason, says] of [["", /No selected text/], ["wayland", /Under Wayland/], ["no-access", /Accessibility.*\[permissions\]/], ["too-long", /20,000/]]) {
    const nothing = setup({ current: { target: null, reason } });
    await Promise.all([nothing.toolbar.press(), nothing.toolbar.press()]);
    assert.equal(nothing.said.length, 1, "a second press waits for the first reading");
    assert.match(nothing.said[0], says);
  }
  const unloaded = setup({ current: { target: { window: 5, app: "Notes", selection: "text" } }, broken: true });
  await unloaded.toolbar.press();
  assert.match(unloaded.said[0], /Worker does not answer/, "the toolbar's page did not load");
  const silent = setup({ current: "down" });
  await silent.toolbar.press();
  assert.match(silent.said[0], /Worker does not answer/);
  const held = setup({ taken: ["Alt+T"] });
  held.toolbar.registerShortcut("Alt+T");
  held.toolbar.registerShortcut("Alt+T");
  assert.equal(held.said.length, 1, "said once");
  assert.match(held.said[0], /\[keyboard\]$/);
}

async function waitsForWhatIsMissing() {
  const s = setup({ stored: { enabled: true } });
  await s.listen();
  s.waits[0].answer(null);
  await settle();
  assert.equal(s.waits.length, 1);
  s.expire(5000);
  await settle();
  assert.equal(s.waits.length, 2, "the Worker was not there");
  s.waits[1].answer({ event: "none", available: false });
  await settle();
  s.expire(60_000);
  await settle();
  assert.equal(s.waits.length, 3);
  const broken = setup({ stored: { enabled: true }, broken: true });
  await broken.listen();
  await broken.selected();
  assert.equal(broken.win().visible, false, "a page that does not load shows nothing");
  assert.equal(broken.waits.length, 2, "and the next selection is tried again");
  // A setting that cannot be written stays as it was, and is said.
  const locked = setup();
  fs.writeFileSync(path.dirname(locked.filePath), "a file where the folder belongs");
  assert.throws(() => locked.call("selection-toolbar:settings", { own: true }, { enabled: true }));
  locked.toolbar.set({ enabled: true });
  assert.equal(locked.toolbar.settings().enabled, false);
  assert.match(locked.said[0], /could not be saved/);
}

(async () => {
  await offUntilSwitchedOn();
  await appearsBesideTheSelection();
  await answersStay();
  await buttonsLeadOn();
  await opensWithTheKeyboard();
  await waitsForWhatIsMissing();
  console.log("selection toolbar checks passed");
})().catch((error) => { console.error(error); process.exit(1); });
