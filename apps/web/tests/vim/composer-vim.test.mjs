// Vim mode in the Web composer: the editor.vim_mode setting turns it on,
// the input then shows NORMAL / INSERT, and keys edit through lib/vim/vim.ts
// while Enter and a quiet Escape still reach the composer.
import assert from "node:assert/strict";
import { test } from "node:test";
import { installLoader } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

globalThis.__vimSettings = { settings: [{ key: "editor.vim_mode", value: false }] };
installLoader({
  stubs: {
    "@/lib/prefs/settings-cache":
      "export const useSettingsFact = (url, fact) => fact(url === '/api/settings?scope=interface' ? globalThis.__vimSettings : undefined);",
  },
});
const window = installDom();
const selection = { rangeCount: 0, anchorNode: null, anchorOffset: 0, focusNode: null, focusOffset: 0, getRangeAt() {}, removeAllRanges() {}, addRange() {}, collapse() {}, extend() {} };
document.getSelection = window.getSelection = () => selection;
document.hasFocus = () => false;
window.requestAnimationFrame = globalThis.requestAnimationFrame = () => 0;
window.cancelAnimationFrame = globalThis.cancelAnimationFrame = () => {};

const { createElement: h, createRef, useState } = await import("react");
const { EditorView } = await import("@codemirror/view");
const { ChatInputRow } = await import("../../components/chat/composer/input/chat-input-row.tsx");
const { vimKeyFromEvent } = await import("../../components/chat/composer/input/vim-keys.ts");
const { vimEnabledIn } = await import("../../lib/vim/vim-setting.ts");

const noop = () => {};

/** A composer input row holding `draft`, with the slash menu `slashOpen`. */
async function mount(draft, { slashOpen = false } = {}) {
  const seen = { keys: [], value: draft };
  function Row() {
    const [input, setInput] = useState(draft);
    seen.value = input;
    return h(ChatInputRow, {
      textareaRef: createRef(), input, setInput,
      onKeyDown: (e) => { seen.keys.push(e.key); if (e.key === "Enter") e.preventDefault(); },
      onPaste: noop, onFocus: noop, onBlur: noop, setCaretPos: noop,
      slashMenuOpen: slashOpen,
      atToken: null, fileMatches: [], fileMenuIndex: 0, setFileMenuIndex: noop,
      fileMenuLoading: false, fileMenuPos: null, pickFile: noop,
    });
  }
  const rendered = await render(h(Row));
  const view = EditorView.findFromDOM(rendered.container.querySelector(".cm-editor"));
  const press = async (...keys) => {
    for (const key of keys) {
      await rendered.act(() => {
        const event = new window.Event("keydown", { bubbles: true, cancelable: true });
        for (const [name, value] of Object.entries({ key, ctrlKey: false, metaKey: false, altKey: false, shiftKey: false, keyCode: 0, isComposing: false })) {
          Object.defineProperty(event, name, { value });
        }
        view.contentDOM.dispatchEvent(event);
      });
    }
  };
  const caret = (pos) => view.dispatch({ selection: { anchor: pos } });
  const badge = () => rendered.container.querySelector("[data-vim-mode]");
  return { rendered, view, press, caret, badge, seen, unmount: () => rendered.unmount() };
}

test("off: no mode label, and Escape and letters reach the composer as before", async () => {
  globalThis.__vimSettings = { settings: [{ key: "editor.vim_mode", value: false }] };
  const row = await mount("hello");
  try {
    assert.equal(row.badge(), null);
    await row.press("Escape");
    assert.deepEqual(row.seen.keys, ["Escape"]);
  } finally { await row.unmount(); }
});

test("on: INSERT label; Escape switches to NORMAL, where keys edit instead of typing", async () => {
  globalThis.__vimSettings = { settings: [{ key: "editor.vim_mode", value: true }] };
  const row = await mount("foo bar");
  try {
    assert.equal(row.badge().textContent, "INSERT");
    assert.equal(row.badge().dataset.vimMode, "insert");
    row.caret(7);
    await row.press("Escape");
    assert.equal(row.badge().textContent, "NORMAL");
    assert.deepEqual(row.seen.keys, [], "the first Escape is vim's, not the composer's");
    await row.press("0", "d", "w");
    assert.equal(row.seen.value, "bar");
    await row.press("u");
    assert.equal(row.seen.value, "foo bar");
    await row.press("A");
    assert.equal(row.badge().textContent, "INSERT");
    assert.equal(row.view.state.selection.main.head, 7);
  } finally { await row.unmount(); }
});

test("on: Enter in NORMAL and a quiet Escape stay with the composer", async () => {
  globalThis.__vimSettings = { settings: [{ key: "editor.vim_mode", value: true }] };
  const row = await mount("send me");
  try {
    await row.press("Escape", "Enter", "Escape");
    assert.deepEqual(row.seen.keys, ["Enter", "Escape"]);
    assert.equal(row.seen.value, "send me");
  } finally { await row.unmount(); }
});

test("on: an open slash menu takes Escape first", async () => {
  globalThis.__vimSettings = { settings: [{ key: "editor.vim_mode", value: true }] };
  const row = await mount("/he", { slashOpen: true });
  try {
    await row.press("Escape");
    assert.deepEqual(row.seen.keys, ["Escape"]);
    assert.equal(row.badge().textContent, "INSERT");
  } finally { await row.unmount(); }
});

test("the setting row and the browser keys vim sees", () => {
  assert.equal(vimEnabledIn(undefined), false);
  assert.equal(vimEnabledIn({ settings: [{ key: "editor.vim_mode", value: true }] }), true);
  const key = (k, mods = {}) => vimKeyFromEvent({ key: k, ctrlKey: false, metaKey: false, altKey: false, ...mods });
  assert.equal(key("d"), "d");
  assert.equal(key("D"), "D");
  assert.equal(key("Escape"), "Escape");
  assert.equal(key("r", { ctrlKey: true }), "ctrl+r");
  assert.equal(key("z", { metaKey: true }), null);
  assert.equal(key("ArrowLeft"), null);
  assert.equal(key("Tab"), null);
});
