import assert from "node:assert/strict";
import test from "node:test";

const { useComposerKeyDown } = await import("../../../../components/chat/composer/input/use-composer-keydown.ts");
const { isMacPlatform } = await import("../../../../lib/shortcut-keys.ts");

function keydown(init, options = {}) {
  const modes = [];
  const handler = useComposerKeyDown({
    input: "hello",
    setInput() {},
    fileMention: { atToken: null, fileMatches: [], fileMenuIndex: 0, setFileMenuIndex() {}, pickFile() {}, closeMenu() {} },
    historyRecall: { historyIndex: -1, setHistoryIndex() {}, recallPrevious: () => false, recallNext() {} },
    slash: { visible: false, closing: false },
    selectSlashCommand() {},
    submit(mode) { modes.push(mode); },
    ...options,
  });
  let prevented = false;
  handler({
    key: "Enter", shiftKey: false, metaKey: false, ctrlKey: false, altKey: false,
    nativeEvent: { isComposing: false, keyCode: 13 },
    preventDefault() { prevented = true; },
    stopPropagation() {},
    ...init,
  });
  return { modes, prevented };
}

test("Enter adds a running message to the current turn", () => {
  assert.deepEqual(keydown({}).modes, ["steer"]);
});

test("Cmd+Enter on macOS and Ctrl+Enter everywhere queue it for the next turn", () => {
  // Elsewhere metaKey is the key of the system, such as the Windows key.
  assert.deepEqual(keydown({ metaKey: true }).modes, isMacPlatform() ? ["queue"] : []);
  assert.deepEqual(keydown({ ctrlKey: true }).modes, ["queue"]);
});

test("Shift+Enter and IME confirmation never submit", () => {
  assert.deepEqual(keydown({ shiftKey: true }).modes, []);
  assert.deepEqual(keydown({ nativeEvent: { isComposing: true, keyCode: 229 } }).modes, []);
});

test("Esc stops a running turn even with text in the draft", () => {
  let stops = 0;
  const stop = () => { stops += 1; };
  const result = keydown({ key: "Escape" }, { canStop: true, stop });
  assert.equal(stops, 1);
  assert.equal(result.prevented, true);
  assert.deepEqual(result.modes, []);
  keydown({ key: "Escape" }, { canStop: false, stop });
  assert.equal(stops, 1, "nothing to stop when idle");
});

test("Esc closes an open slash menu before it stops anything", () => {
  let stops = 0, closed = 0;
  keydown({ key: "Escape" }, {
    canStop: true, stop: () => { stops += 1; },
    slash: { visible: true, closing: false, close: () => { closed += 1; } },
  });
  assert.deepEqual([closed, stops], [1, 0]);
});

test("Enter in the slash menu runs the fully typed command, not the first match", () => {
  const picked = [];
  keydown({}, {
    input: "/new",
    slash: { visible: true, closing: false, activeIndex: -1, matches: [{ name: "/newsletter" }, { name: "/new" }] },
    selectSlashCommand: cmd => picked.push(cmd.name),
  });
  assert.deepEqual(picked, ["/new"]);
});

test("Enter on a bare / picks nothing until a command is named or highlighted", () => {
  const picked = [];
  const options = (activeIndex) => ({
    input: "/",
    slash: { visible: true, closing: false, activeIndex, matches: [{ name: "/compact" }, { name: "/clear" }] },
    selectSlashCommand: cmd => picked.push(cmd.name),
  });
  const result = keydown({}, options(-1));
  assert.deepEqual([picked, result.modes, result.prevented], [[], [], true]);
  keydown({}, options(1));
  assert.deepEqual(picked, ["/clear"]);
});

test("a slash menu fading out lets Up recall history and Return submit", () => {
  const recalled = [];
  const picked = [];
  const options = {
    input: "/skill ",
    slash: { visible: true, closing: true, activeIndex: -1, matches: [{ name: "/skill" }] },
    selectSlashCommand: cmd => picked.push(cmd.name),
    historyRecall: { historyIndex: -1, setHistoryIndex() {}, recallPrevious: () => { recalled.push("up"); return true; }, recallNext() {} },
  };
  keydown({ key: "ArrowUp", currentTarget: { selectionStart: 0, selectionEnd: 0 } }, options);
  assert.deepEqual(recalled, ["up"]);
  const result = keydown({}, options);
  assert.deepEqual([picked, result.modes], [[], ["steer"]]);
  recalled.length = 0;
  keydown({ key: "ArrowUp" }, { ...options, slash: { ...options.slash, closing: false, move() {} } });
  assert.deepEqual(recalled, [], "an open menu keeps the arrows");
});
