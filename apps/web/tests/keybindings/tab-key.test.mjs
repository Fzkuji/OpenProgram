// Tab opens and closes the left sidebar, and stays Tab wherever it has work
// of its own (lib/keybindings/tab-key.ts).
import assert from "node:assert/strict";
import test from "node:test";
import { JSDOM } from "jsdom";

import { tabIsFree } from "../../lib/keybindings/tab-key.ts";
import { ACTIONS } from "../../lib/keybindings/core.ts";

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
  assert.equal(tabIsFree(page(`<div role="listbox" hidden></div><div aria-hidden="true"><div role="menu"></div></div>`)), true, "a menu that is not shown");
});

test("Tab stays Tab in other fields and while a menu or dialog is open", () => {
  assert.equal(tabIsFree(at(page(`<input id="in">`), "in")), false);
  assert.equal(tabIsFree(at(page(`<div id="in" contenteditable="true" tabindex="0"></div>`), "in")), false);
  assert.equal(tabIsFree(page(`<div role="dialog"></div>`)), false);
  assert.equal(tabIsFree(at(page(`<div role="listbox"></div><textarea id="in" data-composer-input></textarea>`), "in")), false);
  assert.equal(tabIsFree(at(page(`<div role="menu"><button id="in"></button></div>`), "in")), false);
});

test("going through the controls with the keyboard, Tab goes on", () => {
  const doc = at(page(`<button id="in"></button>`), "in");
  const button = doc.getElementById("in");
  const matches = button.matches.bind(button);
  for (const visible of [true, false]) {
    button.matches = (selector) => selector === ":focus-visible" ? visible : matches(selector);
    assert.equal(tabIsFree(doc), !visible);
  }
});
