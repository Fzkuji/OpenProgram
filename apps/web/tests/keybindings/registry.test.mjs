// The one place Web shortcuts go through (lib/keybindings/registry.ts): a
// browser key press matched to the table, handlers in table order, a handler
// that passes, chords, recording, the desktop menu's own keys, and what the
// main process is sent. Also the recorder's state machine.
import assert from "node:assert/strict";
import test from "node:test";

const registry = await import("../../lib/keybindings/registry.ts");
const { strokeMatches, strokeFromEvent, electronAccelerator, codeName } = await import("../../lib/keybindings/keyboard-event.ts");
const { keybindingDesktopPayload } = await import("../../lib/keybindings/desktop.ts");
const { recorderStep, IDLE } = await import("../../lib/keybindings/recorder.ts");
const { parseStroke, resolveBindings } = await import("../../lib/keybindings/core.ts");

registry.configureKeybindings({ platform: "mac", surfaces: ["web"] });

function press(key, init = {}) {
  let prevented = false;
  return {
    key, code: init.code ?? "", metaKey: false, ctrlKey: false, altKey: false, shiftKey: false,
    isComposing: false, ...init,
    get defaultPrevented() { return prevented; },
    preventDefault() { prevented = true; },
  };
}

test("a press is matched by where the key sits and by what it typed", () => {
  const stroke = (text) => parseStroke(text, "cmd");
  // Option+U types "¨" on macOS; the key is still U.
  assert.equal(strokeMatches(stroke("mod+alt+u"), press("¨", { code: "KeyU", metaKey: true, altKey: true })), true);
  // "?" is Shift+/: a binding of "?" ignores the shift that typed it.
  assert.equal(strokeMatches(stroke("?"), press("?", { code: "Slash", shiftKey: true })), true);
  assert.equal(strokeMatches(stroke("shift+1"), press("!", { code: "Digit1", shiftKey: true })), true);
  // A shifted letter is not the letter.
  assert.equal(strokeMatches(stroke("mod+k"), press("K", { metaKey: true, shiftKey: true })), false);
  assert.equal(strokeMatches(stroke("mod+k"), press("k", { ctrlKey: true })), false);
  assert.equal(codeName("BracketRight"), "]");
  assert.deepEqual(strokeFromEvent(press("t", { code: "KeyT", metaKey: true, shiftKey: true })),
    { key: "t", ctrl: false, alt: false, shift: true, cmd: true });
  assert.equal(strokeFromEvent(press("Shift")), null, "a lone modifier is not a shortcut");
});

test("handlers run for the keys in force; one that passes lets the next one try", () => {
  const calls = [];
  const offA = registry.registerShortcut("chat.find", () => { calls.push("a"); return false; });
  const offB = registry.registerShortcut("chat.find", () => { calls.push("b"); });
  try {
    const event = press("f", { code: "KeyF", metaKey: true });
    assert.equal(registry.dispatchKeydown(event), true);
    assert.deepEqual(calls, ["a", "b"]);
    assert.equal(event.defaultPrevented, true);
    // The person moves Find; the old key does nothing now.
    registry.setBindings({ "chat.find": "mod+g" });
    assert.equal(registry.dispatchKeydown(press("f", { code: "KeyF", metaKey: true })), false);
    assert.equal(registry.dispatchKeydown(press("g", { code: "KeyG", metaKey: true })), true);
    // A press the focused element already took is left alone.
    const taken = press("g", { code: "KeyG", metaKey: true });
    taken.preventDefault();
    assert.equal(registry.dispatchKeydown(taken), false);
  } finally {
    offA(); offB();
    registry.setBindings({});
  }
});

test("a chord's first key waits for the second", () => {
  const calls = [];
  registry.setBindings({ "chat.find": "mod+k mod+f" });
  const off = registry.registerShortcut("chat.find", () => { calls.push("find"); });
  try {
    const first = press("k", { code: "KeyK", metaKey: true });
    assert.equal(registry.dispatchKeydown(first), true, "the first key is held for the chord");
    assert.equal(first.defaultPrevented, true);
    assert.equal(registry.eventFires("chat.find", press("f", { code: "KeyF", metaKey: true })), true);
    registry.dispatchKeydown(press("f", { code: "KeyF", metaKey: true }));
    assert.deepEqual(calls, ["find"]);
    // Without the first key the second does nothing.
    registry.dispatchKeydown(press("f", { code: "KeyF", metaKey: true }));
    assert.deepEqual(calls, ["find"]);
  } finally {
    off();
    registry.setBindings({});
  }
});

test("nothing fires while a key is being recorded, and the desktop menu keeps its own keys", () => {
  let fired = 0;
  const off = registry.registerShortcut("app.newChat", () => { fired += 1; });
  try {
    const resume = registry.suspendShortcuts();
    assert.equal(registry.dispatchKeydown(press("n", { code: "KeyN", metaKey: true })), false);
    resume();
    assert.equal(registry.dispatchKeydown(press("n", { code: "KeyN", metaKey: true })), true);
    registry.setMenuOwnedByShell(true);
    assert.equal(registry.dispatchKeydown(press("n", { code: "KeyN", metaKey: true })), false, "the App menu's accelerator has it");
    assert.equal(fired, 1);
  } finally {
    registry.setMenuOwnedByShell(false);
    off();
  }
});

test("the desktop main process gets accelerators and page keys", () => {
  const resolved = resolveBindings({ "tabs.close": "none", "app.newChat": "mod+shift+n", "webpage.find": "mod+g" },
    { surfaces: ["web", "desktop"], platform: "mac" });
  const payload = keybindingDesktopPayload(resolved);
  assert.equal(payload.accelerators["tabs.close"], null);
  assert.equal(payload.accelerators["app.newChat"], "CmdOrCtrl+Shift+N");
  assert.equal(payload.accelerators["app.screenshot"], "CmdOrCtrl+Shift+2");
  assert.deepEqual(payload.pageKeys["webpage.find"], [{ key: "g", ctrl: false, alt: false, shift: false, cmd: true }]);
  assert.equal(electronAccelerator(parseStroke("ctrl+alt+=", "cmd"), "cmd"), "Ctrl+Alt+=");
  assert.equal(electronAccelerator(parseStroke("mod++", "ctrl"), "ctrl"), "CmdOrCtrl+Plus");
});

test("recording: a key with a modifier waits for a chord, Esc cancels, a clash waits for Replace", () => {
  const stroke = (text) => parseStroke(text, "cmd");
  let { state } = recorderStep(IDLE, { type: "start", mode: "replace" }, true);
  assert.equal(state.status, "recording");
  let result = recorderStep(state, { type: "key", stroke: stroke("mod+k") }, true);
  assert.equal(result.done, undefined, "⌘K may start a chord");
  result = recorderStep(result.state, { type: "timeout" }, true);
  assert.deepEqual(result.done, [stroke("mod+k")], "no second key: ⌘K alone");
  result = recorderStep(recorderStep(IDLE, { type: "start", mode: "add" }, true).state, { type: "key", stroke: stroke("mod+k") }, true);
  result = recorderStep(result.state, { type: "key", stroke: stroke("mod+s") }, true);
  assert.deepEqual(result.done, [stroke("mod+k"), stroke("mod+s")]);
  // A menu action takes one key: no waiting.
  result = recorderStep(recorderStep(IDLE, { type: "start", mode: "replace" }, false).state, { type: "key", stroke: stroke("mod+k") }, false);
  assert.deepEqual(result.done, [stroke("mod+k")]);
  // A key without a modifier is the shortcut at once.
  result = recorderStep(recorderStep(IDLE, { type: "start", mode: "replace" }, true).state, { type: "key", stroke: stroke("f") }, true);
  assert.deepEqual(result.done, [stroke("f")]);
  assert.deepEqual(recorderStep(state, { type: "escape" }, true).state, IDLE);
  const clash = recorderStep(state, { type: "clash", sequence: [stroke("mod+k")], clashes: ["app.commandPalette"] }, true).state;
  assert.equal(clash.status, "conflict");
  assert.deepEqual(clash.clashes, ["app.commandPalette"]);
  assert.deepEqual(recorderStep(clash, { type: "cancel" }, true).state, IDLE);
});
