// The shared shortcut rules (lib/keybindings/core.ts): the key syntax, how the
// person's file resolves against the defaults, conflicts, and the entries a
// recorded key writes. The terminal UI runs the same file.
import assert from "node:assert/strict";
import test from "node:test";

const core = await import("../../lib/keybindings/core.ts");
const {
  ACTIONS, GROUPS, applyChanges, clashesWith, conflictsOf, defaultBindings, formatSequence,
  formatTerminal, parseSequence, parseStroke, planAssign, resolveBindings, serializeSequence,
  actionFires, chordStart, sameStroke,
} = core;

const web = { surfaces: ["web", "desktop"], platform: "mac" };
const seq = (text, primary = "cmd") => parseSequence(text, primary);

test("every action has a known group, a title in both languages and readable default keys", () => {
  const groups = new Set(GROUPS.map((g) => g.id));
  const ids = new Set();
  for (const action of ACTIONS) {
    assert.ok(!ids.has(action.id), `${action.id} is declared once`);
    ids.add(action.id);
    assert.ok(groups.has(action.group), action.id);
    assert.ok(action.title.en && action.title.zh, action.id);
    for (const keys of [action.keys, action.keysMac ?? [], action.keysWindows ?? []]) {
      for (const k of keys) assert.ok(parseSequence(k, "ctrl"), `${action.id}: ${k}`);
    }
  }
});

test("mod is ⌘ in a macOS window and Ctrl everywhere else; a lone + is a key", () => {
  assert.deepEqual(parseStroke("mod+shift+t", "cmd"), { key: "t", ctrl: false, alt: false, shift: true, cmd: true });
  assert.deepEqual(parseStroke("mod+shift+t", "ctrl"), { key: "t", ctrl: true, alt: false, shift: true, cmd: false });
  assert.equal(parseStroke("mod++", "cmd").key, "+");
  assert.equal(parseStroke("+", "cmd").key, "+");
  assert.equal(parseStroke("Option+Esc", "cmd").alt, true);
  assert.equal(parseStroke("hyper+k", "cmd"), null);
  assert.equal(parseStroke("ctrl+notakey", "cmd"), null);
  assert.equal(parseSequence("mod+k mod+s mod+x", "cmd"), null, "a chord is two keys at most");
});

test("the file's spelling keeps mod, so one line works on every platform", () => {
  assert.equal(serializeSequence(seq("cmd+shift+t"), "cmd"), "mod+shift+t");
  assert.equal(serializeSequence(seq("ctrl+alt+r"), "cmd"), "ctrl+alt+r");
  assert.equal(serializeSequence(parseSequence("ctrl+k ctrl+s", "ctrl"), "ctrl"), "mod+k mod+s");
  for (const text of ["mod+k", "alt+space", "mod+k mod+s", "shift+1", "?"]) {
    assert.equal(serializeSequence(seq(text), "cmd"), text, text);
  }
});

test("keys are drawn the way each platform writes them", () => {
  assert.equal(formatSequence(seq("mod+shift+t"), "mac"), "⇧⌘T");
  assert.equal(formatSequence(seq("ctrl+alt+left"), "mac"), "⌃⌥←");
  assert.equal(formatSequence(parseSequence("mod+shift+t", "ctrl"), "windows"), "Ctrl+Shift+T");
  assert.equal(formatSequence(parseSequence("mod+k mod+s", "ctrl"), "linux"), "Ctrl+K Ctrl+S");
  assert.equal(formatSequence(seq("escape"), "mac"), "Esc");
  assert.equal(formatTerminal(parseSequence("ctrl+x up", "ctrl")), "ctrl+x ↑");
});

test("defaults follow the platform and the surface", () => {
  const mac = defaultBindings(web);
  const windows = defaultBindings({ surfaces: ["web"], platform: "windows" });
  assert.equal(formatSequence(mac.byAction["app.commandPalette"][0], "mac"), "⌘K");
  assert.equal(formatSequence(windows.byAction["app.commandPalette"][0], "windows"), "Ctrl+K");
  assert.deepEqual(windows.byAction["split.tileLeft"], [], "the ⌃⌥ tiling keys are macOS only");
  assert.ok(mac.byAction["webpage.find"], "the App has web page keys");
  assert.equal(windows.byAction["webpage.find"], undefined, "a browser tab has none");
  assert.equal(windows.byAction["app.contextSearch"], undefined, "the terminal's actions are its own");
  assert.equal(formatSequence(mac.byAction["app.permissionCycle"][0], "mac"), "⇧⇥");
  assert.equal(formatSequence(windows.byAction["app.toolsExpand"][0], "windows"), "Ctrl+O");
});

test("a key the person binds is taken from the default that had it", () => {
  const resolved = resolveBindings({ "app.newChat": "mod+k" }, web);
  assert.deepEqual(resolved.warnings, []);
  assert.deepEqual(resolved.conflicts, []);
  assert.ok(sameStroke(resolved.byAction["app.newChat"][0][0], seq("mod+k")[0]));
  assert.deepEqual(resolved.byAction["app.commandPalette"], [], "the palette gave ⌘K up");
  assert.ok(resolved.overridden.has("app.newChat"));
});

test("contexts that never see the same press keep their keys", () => {
  // The conversation and the run graph are different places: F can be
  // find in one and still focus the agent in the other.
  const graph = resolveBindings({ "chat.find": "f" }, web);
  assert.equal(graph.byAction["graph.focusAgent"].length, 1);
  // A global key reaches everywhere, so it is taken from the graph too.
  const global = resolveBindings({ "app.newChat": "f" }, web);
  assert.equal(global.byAction["graph.focusAgent"].length, 0);
});

test("two of the person's own bindings on one key are a conflict, and both keep it", () => {
  const resolved = resolveBindings({ "app.newChat": "mod+j", "chat.find": "mod+j" }, web);
  assert.deepEqual(resolved.conflicts, [{ keys: "mod+j", actions: ["app.newChat", "chat.find"] }]);
  assert.equal(resolved.byAction["app.newChat"].length, 1);
  assert.equal(resolved.byAction["chat.find"].length, 1);
  assert.deepEqual(conflictsOf(resolved, "chat.find"), [{ keys: "mod+j", other: "app.newChat" }]);
  // A chord that starts with a key the other holds clashes too.
  const prefix = resolveBindings({ "app.newChat": "mod+j", "chat.find": "mod+j mod+t" }, web);
  assert.equal(prefix.conflicts.length, 1);
});

test("what the file cannot use becomes a warning and the rest still applies", () => {
  const resolved = resolveBindings({
    $schema: "ignored",
    "no.such": "mod+x",
    "app.newChat": "hyper+n",
    "tabs.next": "mod+k mod+n",
    "chat.find": "j k",
    "input.voice": "alt+v alt+v",
    "app.contextSearch": "ctrl+t",
    "app.openSettings": "mod+;",
  }, web);
  assert.deepEqual(resolved.warnings, [
    'keybindings: unknown action "no.such"',
    'keybindings: "app.newChat": cannot read key "hyper+n"',
    'keybindings: "tabs.next": "mod+k mod+n" is a chord; this action takes one key',
    'keybindings: "chat.find": "j k": a chord starts with a key held with a modifier',
    'keybindings: "input.voice": "alt+v alt+v" is a chord; this action takes one key',
  ]);
  assert.ok(resolved.overridden.has("app.openSettings"));
  assert.equal(resolved.overridden.size, 1, "the terminal's action is left for the terminal");
});

test("a chord fires on its second key, and only then", () => {
  const resolved = resolveBindings({ "chat.find": "mod+k mod+t" }, web);
  const press = (text) => (stroke) => sameStroke(stroke, seq(text)[0]);
  assert.deepEqual(resolved.byAction["app.commandPalette"], [], "⌘K now starts the chord");
  assert.ok(sameStroke(chordStart(resolved, press("mod+k")), seq("mod+k")[0]));
  assert.equal(actionFires(resolved, "chat.find", press("mod+t"), null), false);
  assert.equal(actionFires(resolved, "chat.find", press("mod+t"), seq("mod+k")[0]), true);
  // ⌘T after ⌘K is the chord, not whatever ⌘T does alone.
  assert.equal(actionFires(resolved, "tabs.new", press("mod+t"), seq("mod+k")[0]), false);
  assert.equal(actionFires(resolved, "tabs.new", press("mod+t"), null), true);
});

test("recording a key writes the entries that give it to the action", () => {
  const overrides = { "chat.find": "mod+j", "app.contextSearch": "ctrl+t" };
  const resolved = resolveBindings(overrides, web);
  // A key another of the person's bindings holds moves: that one loses it.
  const changes = planAssign(resolved, overrides, "app.newChat", [seq("mod+j")]);
  assert.deepEqual(changes, { "app.newChat": "mod+j", "chat.find": "none" });
  assert.deepEqual(applyChanges(overrides, changes), { "chat.find": "none", "app.contextSearch": "ctrl+t", "app.newChat": "mod+j" });
  // A default holder needs no entry: it gives the key up on its own.
  assert.deepEqual(clashesWith(resolved, "app.newChat", seq("mod+k")), ["app.commandPalette"]);
  assert.deepEqual(planAssign(resolved, overrides, "app.newChat", [seq("mod+k")]), { "app.newChat": "mod+k" });
  // Going back to the default key is no entry at all; no key is "none"; two keys a list.
  assert.deepEqual(planAssign(resolved, overrides, "chat.find", [seq("mod+f")]), { "chat.find": null });
  assert.deepEqual(planAssign(resolved, overrides, "app.newChat", []), { "app.newChat": "none" });
  assert.deepEqual(planAssign(resolved, overrides, "app.newChat", [seq("mod+n"), seq("mod+shift+n")]), { "app.newChat": ["mod+n", "mod+shift+n"] });
});

test("only a settings notice naming keybindings.json, or a reconnect, reads the file again", async () => {
  const { concernsKeybindings, KEYBINDINGS_CHANGE_KEY } = await import("../../lib/keybindings/core.ts");
  assert.equal(concernsKeybindings(null), true);
  assert.equal(concernsKeybindings([KEYBINDINGS_CHANGE_KEY]), true);
  assert.equal(concernsKeybindings(["editor"]), false);
  assert.equal(concernsKeybindings([]), false);
});
