// Tab opens and closes the left sidebar, and stays Tab wherever it has work
// of its own (lib/keybindings/tab-key.ts).
import assert from "node:assert/strict";
import test from "node:test";
import { JSDOM } from "jsdom";

import { tabIsFree } from "../../lib/keybindings/tab-key.ts";
import { ACTIONS } from "../../lib/keybindings/core.ts";
import { dispatchKeydown, registerShortcut } from "../../lib/keybindings/registry.ts";

const page = (html) => {
  const { window } = new JSDOM(`<body>${html}</body>`);
  // Nothing is laid out here: what is not hidden counts as drawn.
  window.Element.prototype.getClientRects = function () { return this.closest("[hidden]") ? [] : [{}]; };
  return window.document;
};
const at = (doc, id) => { doc.getElementById(id).focus(); return doc; };

test("the left sidebar's shortcut is Tab", () => {
  assert.deepEqual(ACTIONS.find((action) => action.id === "app.toggleSidebar").keys, ["tab"]);
});

test("Tab is free on the page and in the message input", () => {
  assert.equal(tabIsFree(page("")), true);
  assert.equal(tabIsFree(at(page(`<div id="in" data-composer-input contenteditable="true" tabindex="0"></div>`), "in")), true);
  assert.equal(
    tabIsFree(page(`<div role="listbox" hidden></div><div aria-hidden="true"><div role="menu"></div></div><div role="menu" data-state="closed"></div>`)),
    true,
    "a hidden or closing menu/dialog does not block Tab",
  );
});

test("tabIsFree skips getClientRects() for hidden, closed, inert, display:none, and rail-hidden layers (0 forced layout reads)", () => {
  const doc = page(`
    <div role="listbox" hidden></div>
    <div aria-hidden="true"><div role="menu"></div></div>
    <div inert><div role="dialog"></div></div>
    <div role="menu" data-state="closed"></div>
    <div data-rail-hidden><div role="dialog"></div></div>
    <div role="dialog" style="display: none"></div>
  `);
  let rectReads = 0;
  for (const el of doc.querySelectorAll("[role='dialog'], [role='menu'], [role='listbox']")) {
    el.getClientRects = () => { rectReads += 1; return [{}]; };
  }
  assert.equal(tabIsFree(doc), true);
  assert.equal(rectReads, 0, "closed/hidden overlays must never trigger getClientRects() forced layout on Tab");
});

test("Tab stays Tab in other fields and while a menu or dialog is open", () => {
  assert.equal(tabIsFree(at(page(`<input id="in">`), "in")), false);
  assert.equal(tabIsFree(at(page(`<textarea id="in"></textarea>`), "in")), false);
  assert.equal(tabIsFree(at(page(`<select id="in"><option>a</option></select>`), "in")), false);
  assert.equal(tabIsFree(at(page(`<div id="in" contenteditable="true" tabindex="0"></div>`), "in")), false);
  assert.equal(tabIsFree(at(page(`<div id="in" role="textbox" tabindex="0"></div>`), "in")), false);
  assert.equal(tabIsFree(page(`<div role="dialog"></div>`)), false);
  assert.equal(tabIsFree(at(page(`<div role="dialog"></div><button id="in"></button>`), "in")), false, "an open dialog blocks Tab even when focus sits on an outside button");
  assert.equal(tabIsFree(at(page(`<div role="listbox"></div><textarea id="in" data-composer-input></textarea>`), "in")), false);
  assert.equal(tabIsFree(at(page(`<div role="menu"><button id="in"></button></div>`), "in")), false);
});

test("Tab stays free on focused buttons, triggers, links and controls even when :focus-visible matches", () => {
  const controls = [
    `<button id="in" type="button">Action</button>`,
    `<button id="in" type="button" role="combobox" aria-expanded="false">Model</button>`,
    `<button id="in" type="button" role="switch" aria-checked="true"></button>`,
    `<button id="in" type="button" role="tab" aria-selected="true">Tab</button>`,
    `<div id="in" role="button" tabindex="0">Chip</div>`,
    `<a id="in" href="#chat">Nav</a>`,
  ];
  for (const html of controls) {
    const doc = at(page(html), "in");
    const el = doc.getElementById("in");
    const matches = el.matches.bind(el);
    for (const visible of [true, false]) {
      el.matches = (selector) => selector === ":focus-visible" ? visible : matches(selector);
      assert.equal(tabIsFree(doc), true, `${html} with :focus-visible=${visible} must still run Tab shortcut`);
    }
  }
});

test("dispatchKeydown prevents default Tab traversal when focus sits on a :focus-visible button", () => {
  const doc = at(page(`<button id="a">A</button><button id="b">B</button>`), "a");
  const buttonA = doc.getElementById("a");
  const origMatches = buttonA.matches.bind(buttonA);
  buttonA.matches = (selector) => selector === ":focus-visible" ? true : origMatches(selector);

  let toggled = 0;
  const unregister = registerShortcut("app.toggleSidebar", (event) => {
    if ((event.key === "Tab" || event.code === "Tab") && !tabIsFree(doc)) return false;
    if (!event.repeat) toggled += 1;
  });

  try {
    let prevented = false;
    const event = {
      key: "Tab",
      code: "Tab",
      ctrlKey: false,
      altKey: false,
      shiftKey: false,
      metaKey: false,
      repeat: false,
      isComposing: false,
      get defaultPrevented() { return prevented; },
      preventDefault() { prevented = true; },
    };
    const handled = dispatchKeydown(event);
    assert.equal(handled, true);
    assert.equal(prevented, true, "Tab must call preventDefault so browser focus does not jump to button B");
    assert.equal(toggled, 1);
  } finally {
    unregister();
  }
});
