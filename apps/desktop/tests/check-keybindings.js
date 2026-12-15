// The main process takes the keys a window resolved: the menu's accelerators
// and the web page keys follow them, and the defaults stand until then.
const assert = require("node:assert/strict");
const path = require("node:path");

const { DEFAULT_ACCELERATORS, createKeybindings, inputMatches } = require(path.join(__dirname, "..", "main", "keybindings.js"));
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
console.log("keybindings: ok");
