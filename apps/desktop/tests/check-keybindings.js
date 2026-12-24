// The main process takes the keys a window resolved: the menu's accelerators
// and the web page keys follow them, and the defaults stand until then.
const assert = require("node:assert/strict");
const path = require("node:path");

const { DEFAULT_ACCELERATORS, createKeybindings, inputMatches, registerSystemShortcuts } = require(path.join(__dirname, "..", "main", "keybindings.js"));
const table = require(path.join(__dirname, "..", "..", "..", "openprogram", "state", "user", "keybinding_actions.json"));

// Every menu action of the table has a default accelerator here.
const menuIds = table.actions.filter((a) => a.menu).map((a) => a.id).sort();
assert.deepEqual(Object.keys(DEFAULT_ACCELERATORS).sort(), menuIds);

const keys = createKeybindings({ platform: "darwin" });
assert.equal(keys.accelerator("tabs.close"), "CmdOrCtrl+W");
const cmd = (key, extra = {}) => ({ type: "keyDown", key, meta: true, control: false, alt: false, shift: false, ...extra });
assert.equal(keys.pageAction(cmd("f")), "webpage.find");
assert.equal(keys.pageAction(cmd("R", { shift: true })), "webpage.forceReload");
assert.equal(keys.pageAction(cmd("+", { shift: true })), "webpage.zoomIn");
assert.equal(keys.pageAction(cmd("k")), "app.commandPalette");
assert.equal(keys.pageAction({ type: "keyDown", key: "f", control: true }), null, "Ctrl+F is not ⌘F on macOS");

let changed = 0;
keys.onChange(() => { changed += 1; });
assert.equal(keys.set({
  accelerators: { "tabs.close": null, "app.newChat": "CmdOrCtrl+Shift+N" },
  pageKeys: { "webpage.find": [{ key: "g", ctrl: false, alt: false, shift: false, cmd: true }] },
}), true);
assert.equal(changed, 1);
assert.equal(keys.accelerator("tabs.close"), undefined, "switched off: no accelerator");
assert.equal(keys.accelerator("app.newChat"), "CmdOrCtrl+Shift+N");
assert.equal(keys.pageAction(cmd("g")), "webpage.find");
assert.equal(keys.pageAction(cmd("f")), null);
// The same keys again change nothing.
keys.set({
  accelerators: { "tabs.close": null, "app.newChat": "CmdOrCtrl+Shift+N" },
  pageKeys: { "webpage.find": [{ key: "g", ctrl: false, alt: false, shift: false, cmd: true }] },
});
assert.equal(changed, 1);

assert.equal(inputMatches({ key: "left", ctrl: false, alt: true, shift: false, cmd: false }, { key: "ArrowLeft", alt: true }), true);

// A system-wide key moves between the screenshot, Quick Entry and dictation in
// one change ("Replace" in Settings), and an action switched off holds none.
const held = new Map();
const globalShortcut = {
  register: (accelerator, run) => (held.has(accelerator) ? false : Boolean(held.set(accelerator, run))),
  unregister: (accelerator) => { held.delete(accelerator); },
};
const refused = [];
const windowsDir = path.join(__dirname, "..", "main", "windows");
const parts = { app: { on() {} }, ipcMain: { handle() {}, on() {} }, globalShortcut, path, screen: { on() {} } };
const system = {
  screenshots: require(path.join(windowsDir, "screenshot.js")).createScreenshot(parts),
  quickEntry: require(path.join(windowsDir, "quick-entry.js")).createQuickEntry(parts),
  dictation: require(path.join(windowsDir, "dictation.js")).createDictation(parts),
  liveControl: require(path.join(windowsDir, "live-control-bar.js")).createLiveControlBar({
    ...parts, platform: "win32", onShortcutRefused: (accelerator) => refused.push(accelerator),
  }),
};
const own = createKeybindings({ platform: "win32" });
const use = (accelerators) => {
  own.set({ accelerators });
  registerSystemShortcuts(own, system);
  return [...held.keys()].sort();
};
registerSystemShortcuts(own, system);
assert.deepEqual([...held.keys()].sort(), ["Alt+Shift+Space", "CmdOrCtrl+Shift+2"]);
assert.deepEqual(use({ "app.dictate": "F9" }), ["Alt+Shift+Space", "CmdOrCtrl+Shift+2", "F9"]);
assert.deepEqual(use({ "app.dictate": null, "app.quickEntry": "F9" }), ["CmdOrCtrl+Shift+2", "F9"], "Quick Entry takes dictation's key");
const screenshotKey = held.get("CmdOrCtrl+Shift+2");
assert.deepEqual(use({ "app.dictate": "CmdOrCtrl+Shift+2", "app.screenshot": null }), ["Alt+Shift+Space", "CmdOrCtrl+Shift+2"]);
assert.notEqual(held.get("CmdOrCtrl+Shift+2"), screenshotKey, "dictation takes the screenshot's key");
assert.deepEqual(use({ "app.screenshot": null, "app.quickEntry": null, "app.liveControl": "F8" }), ["F8"]);
assert.deepEqual(use({ "app.screenshot": "F7", "app.quickEntry": null, "app.liveControl": "F7" }), ["F7"]);
use({ "app.screenshot": "F7", "app.quickEntry": "F6", "app.liveControl": "F7" });
assert.deepEqual(refused, ["F7"], "a key that is taken is reported once");
assert.deepEqual(use({ "app.screenshot": null, "app.quickEntry": null }), []);
console.log("keybindings: ok");
