// While a sidebar or panel moves, the composer's input in each pane of a
// split view changes width in every frame. CodeMirror's ResizeObserver then
// asks for a measurement, which it runs in an animation frame, before that
// frame's layout: a forced style and layout in the frames of the move. The
// input holds those requests until the move ends and measures once after.
import assert from "node:assert/strict";
import { test } from "node:test";
import { installLoader } from "../../../_support/load.mjs";
import { installDom, render, resizeObservers } from "../../../_support/dom.mjs";

installLoader();
const window = installDom();
const selection = { rangeCount: 0, anchorNode: null, anchorOffset: 0, focusNode: null, focusOffset: 0, getRangeAt() {}, removeAllRanges() {}, addRange() {}, collapse() {}, extend() {} };
document.getSelection = window.getSelection = () => selection;
document.hasFocus = () => false;
// Animation frames run only when the test says so.
const frames = new Map();
let frameId = 0;
window.requestAnimationFrame = globalThis.requestAnimationFrame = (callback) => { frames.set(++frameId, callback); return frameId; };
window.cancelAnimationFrame = globalThis.cancelAnimationFrame = (id) => { frames.delete(id); };
const runFrame = () => { const callbacks = [...frames.values()]; frames.clear(); callbacks.forEach((callback) => callback(performance.now())); };

const { createElement: h, createRef, startTransition, Suspense } = await import("react");
const { EditorView } = await import("@codemirror/view");
const { MarkdownEditor } = await import("../../../../components/chat/composer/input/markdown-editor.tsx");
const { railsMoving } = await import("../../../../lib/tabs/canvas/rail-motion.ts");
const { setCanvasDragFlag } = await import("../../../../lib/tabs/canvas/canvas-motion.ts");

const noop = () => {};
const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/** A rail's width transition, as the browser reports it. */
function transition(target, type, propertyName = "width") {
  const event = new window.Event(type, { bubbles: true });
  Object.defineProperty(event, "propertyName", { value: propertyName });
  target.dispatchEvent(event);
}

async function mountEditor() {
  const shell = document.body.appendChild(document.createElement("div"));
  shell.className = "sidebar right-sidebar rail-shell";
  const rendered = await render(h(MarkdownEditor, {
    value: "a draft that wraps", textareaRef: createRef(),
    onChange: noop, onCaret: noop, onKeyDown: noop, onPaste: noop, onFocus: noop, onBlur: noop,
  }));
  const view = EditorView.findFromDOM(rendered.container.querySelector(".cm-editor"));
  // CodeMirror's measurement reads layout linkedom does not have; count it,
  // and leave the view ready to schedule the next one as it would.
  let measured = 0;
  view.measure = () => { measured += 1; view.measureScheduled = -1; };
  runFrame();
  measured = 0;
  /** One frame of the input changing width: CodeMirror's own observer, and
   *  the 50 ms it waits before asking for a measurement. */
  const resize = async () => {
    view.docView.lastUpdate = 0;
    resizeObservers.trigger(view.scrollDOM);
    await wait(60);
  };
  return { shell, view, resize, measured: () => measured, async unmount() { await rendered.unmount(); shell.remove(); } };
}

test("a rail moving holds the input's measurements; it measures once, in the frame after the move", async () => {
  const editor = await mountEditor();
  try {
    transition(editor.shell, "transitionrun");
    assert.equal(railsMoving(), true);
    for (let i = 0; i < 3; i += 1) {
      await editor.resize();
      assert.equal(frames.size, 0, "no frame callback measures while the rail moves");
      runFrame();
    }
    assert.equal(editor.measured(), 0);
    transition(editor.shell, "transitionend");
    assert.equal(railsMoving(), false);
    assert.equal(editor.measured(), 0, "not in the move's last frame");
    runFrame();
    assert.equal(frames.size, 1, "the held requests become one measurement");
    runFrame();
    assert.equal(editor.measured(), 1);
    runFrame();
    assert.equal(editor.measured(), 1, "once");
  } finally { await editor.unmount(); }
});

test("at rest the input measures after a resize as before", async () => {
  const editor = await mountEditor();
  try {
    await editor.resize();
    assert.equal(frames.size, 1);
    runFrame();
    assert.equal(editor.measured(), 1);
  } finally { await editor.unmount(); }
});

test("a reversed move keeps holding; a move of another property or element does not hold", async () => {
  const editor = await mountEditor();
  try {
    // Turned around mid-move: the browser cancels the transition and starts another.
    transition(editor.shell, "transitionrun");
    transition(editor.shell, "transitioncancel");
    transition(editor.shell, "transitionrun");
    await editor.resize();
    assert.equal(frames.size, 0);
    transition(editor.shell, "transitionend");
    runFrame(); runFrame();
    assert.equal(editor.measured(), 1);
    // A fade inside the rail, and a width transition on something that is not a rail.
    transition(editor.shell, "transitionrun", "opacity");
    const other = document.body.appendChild(document.createElement("div"));
    transition(other, "transitionrun");
    assert.equal(railsMoving(), false);
    await editor.resize();
    assert.equal(frames.size, 1);
    other.remove();
  } finally { await editor.unmount(); }
});

test("a rail removed mid-move does not leave the input holding", async () => {
  const editor = await mountEditor();
  try {
    transition(editor.shell, "transitionrun");
    assert.equal(railsMoving(), true);
    editor.shell.remove();
    assert.equal(railsMoving(), false);
  } finally { await editor.unmount(); }
});

test("a canvas drag holds the input's measurements too", async () => {
  const editor = await mountEditor();
  try {
    setCanvasDragFlag(true);
    await editor.resize();
    assert.equal(frames.size, 0);
    setCanvasDragFlag(false);
    runFrame(); runFrame();
    assert.equal(editor.measured(), 1);
  } finally { setCanvasDragFlag(false); await editor.unmount(); }
});

test("a move that starts again before the frame after it keeps holding", async () => {
  const editor = await mountEditor();
  try {
    transition(editor.shell, "transitionrun");
    await editor.resize();
    transition(editor.shell, "transitionend");
    transition(editor.shell, "transitionrun");
    runFrame();
    assert.equal(frames.size, 0, "still moving: nothing measured");
    transition(editor.shell, "transitionend");
    runFrame(); runFrame();
    assert.equal(editor.measured(), 1);
  } finally { await editor.unmount(); }
});

/** Replacing an EditorView's state also asks it to measure a temporary
 *  line, even when the field was never edited and both drafts are empty. */
async function switchingEditor(t) {
  const textareaRef = createRef();
  const writes = [];
  const field = (historyKey, value, sibling = null) => h(Suspense, null, h(MarkdownEditor, {
    historyKey, value, textareaRef, id: "composer-chat-input", ariaLabel: "Write",
    onChange: (text) => writes.push([historyKey, text]),
    onCaret: noop, onKeyDown: noop, onPaste: noop, onFocus: noop, onBlur: noop,
  }), sibling);
  const rendered = await render(field("a", ""));
  const view = EditorView.findFromDOM(rendered.container.querySelector(".cm-editor"));
  view.measure = () => { view.measureScheduled = -1; };
  runFrame();
  t.after(() => rendered.unmount());
  return {
    view, writes, input: textareaRef.current,
    show: (key, value = "") => rendered.rerender(field(key, value)),
    begin: (key, sibling) => rendered.act(() => startTransition(() => rendered.root.render(field(key, "", sibling)))),
  };
}

test("untouched empty editors change owner without recreating or measuring their line", async (t) => {
  const { view, writes, show } = await switchingEditor(t);
  const first = view.contentDOM.firstChild;
  for (const key of ["b", "c", "d"]) {
    await show(key);
    assert.ok(view.contentDOM.firstChild === first, "an untouched empty line stays mounted");
    assert.equal(frames.size, 0, "no new CodeMirror measurement");
  }
  view.dispatch({ changes: { from: 0, insert: "own" } });
  assert.deepEqual(writes, [["d", "own"]]);
});

test("editing back to empty cannot transfer undo, redo, cursor or subsequent writes", async (t) => {
  const { undo, redo, undoDepth } = await import("@codemirror/commands");
  const { view, writes, show, input } = await switchingEditor(t);
  view.dispatch({ changes: { from: 0, insert: "private" } });
  view.dispatch({ changes: { from: 0, to: 7 } });
  assert.ok(undoDepth(view.state) > 0);
  await show("b");
  assert.equal(undo(view), false);
  assert.equal(redo(view), false);
  assert.equal(input.value, "");
  view.dispatch({ changes: { from: 0, insert: "next" } });
  assert.deepEqual(writes.at(-1), ["b", "next"]);
  input.setSelectionRange(1, 2);
  await show("c", "next");
  assert.deepEqual([input.selectionStart, input.selectionEnd], [4, 4]);
  assert.equal(undo(view), false);
  assert.deepEqual(writes, [["a", "private"], ["a", ""], ["b", "next"]]);
});

test("an IME, an uncommitted DOM edit, a pending cursor or a read-only extension requires a new editor state", async (t) => {
  const { StateEffect, EditorState } = await import("@codemirror/state");
  const { view, show, input, writes } = await switchingEditor(t);
  for (const entry of ["IME", "DOM", "pending", "read-only"]) {
    if (entry === "IME") Object.defineProperty(view, "compositionStarted", { value: true, configurable: true });
    if (entry === "DOM") Object.defineProperty(view.contentDOM, "textContent", { value: "uncommitted", configurable: true });
    if (entry === "pending") input.setSelectionRange(2, 2);
    if (entry === "read-only") view.dispatch({ effects: StateEffect.appendConfig.of(EditorState.readOnly.of(true)) });
    const before = view.state;
    await show(entry);
    delete view.compositionStarted;
    delete view.contentDOM.textContent;
    assert.ok(view.state !== before, entry);
    assert.equal(view.state.readOnly, false);
    assert.equal(input.value, "");
    assert.equal(view.contentDOM.textContent, "");
  }
  await show("read-only", "incoming");
  assert.equal(input.selectionStart, "incoming".length);
  assert.deepEqual(writes, []);
});

test("uncommitted chat switches cannot redirect edits from the visible draft", async (t) => {
  const { view, writes, begin, show } = await switchingEditor(t);
  let blocked = false;
  const pending = new Promise(noop);
  function Wait() {
    blocked = true;
    throw pending;
  }
  await begin("b", h(Wait));
  assert.ok(blocked);
  view.dispatch({ changes: { from: 0, insert: "visible" } });
  assert.deepEqual(writes, [["a", "visible"]]);
  await show("c");
  assert.equal(view.state.doc.length, 0);
  view.dispatch({ changes: { from: 0, insert: "new" } });
  assert.deepEqual(writes.at(-1), ["c", "new"]);
});

test("focus survives a full reset and an empty undo destination has no redo from the previous chat", async (t) => {
  const { redo, undo, redoDepth } = await import("@codemirror/commands");
  const { view, show } = await switchingEditor(t);
  const before = view.state;
  let focused = 0;
  Object.defineProperty(view, "hasFocus", { value: true, configurable: true });
  view.focus = () => { focused++; };
  await show("b");
  assert.ok(view.state !== before);
  assert.equal(focused, 1);
  delete view.hasFocus;
  await show("c");
  view.dispatch({ changes: { from: 0, insert: "history" } });
  assert.ok(undo(view));
  assert.equal(view.state.doc.length, 0);
  assert.ok(redoDepth(view.state) > 0);
  await show("d");
  assert.equal(redo(view), false);
});

test("an active composition ends on the outgoing draft before focus returns", async (t) => {
  const { view, writes, show } = await switchingEditor(t);
  Object.defineProperties(view, {
    hasFocus: { value: true, writable: true, configurable: true },
    compositionStarted: { value: true, writable: true, configurable: true },
  });
  // A real browser finishes the IME when focus leaves its editable node.
  view.contentDOM.blur = () => {
    view.compositionStarted = false;
    view.hasFocus = false;
    view.dispatch({ changes: { from: 0, insert: "在" } });
  };
  view.focus = () => { view.hasFocus = true; };
  await show("b");
  assert.equal(view.compositionStarted, false);
  assert.deepEqual(writes, [["a", "在"]]);
  assert.equal(view.state.doc.length, 0);
  assert.equal(view.hasFocus, true);
  delete view.hasFocus;
  delete view.compositionStarted;
});
