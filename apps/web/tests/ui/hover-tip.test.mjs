/** HoverTip: what a control carries at rest, and when its tip comes and goes. */
import assert from "node:assert/strict";
import { afterEach, beforeEach, describe, test } from "node:test";

import { installLoader } from "../_support/load.mjs";
import { installDom, render, setRect } from "../_support/dom.mjs";

installLoader();
installDom();
// linkedom computes no styles: nothing is animated or scrolls.
const style = new Proxy({ getPropertyValue: () => "" }, { get: (own, name) => own[name] ?? (name === "animationName" ? "none" : "0px") });
globalThis.getComputedStyle = window.getComputedStyle = () => style;

const { createElement: h } = await import("react");
const { HoverTip, TipBody, HOVER_TIP_DELAY_MS } = await import("../../components/ui/tooltip.tsx");

let view;
const real = [window.setTimeout, window.clearTimeout];
beforeEach((t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  window.setTimeout = globalThis.setTimeout;
  window.clearTimeout = globalThis.clearTimeout;
});
afterEach(async (t) => {
  await view?.unmount();
  view = undefined;
  t.mock.timers.reset();
  [window.setTimeout, window.clearTimeout] = real;
});

const tip = () => document.querySelector('[data-slot="tooltip-content"]');
const said = () => tip()?.querySelector('[role="tooltip"]')?.textContent ?? tip()?.textContent;
function send(target, type, { pointerType = "mouse", relatedTarget = null, bubbles = true } = {}) {
  const event = new window.Event(type, { bubbles, cancelable: true });
  Object.assign(event, {});
  for (const [name, value] of Object.entries({ pointerType, relatedTarget, clientX: 5, clientY: 5 })) {
    Object.defineProperty(event, name, { value });
  }
  target.dispatchEvent(event);
}
// React hears "enter" and "leave" from over and out.
const enter = (target, more) => view.act(() => { send(target, "pointerover", more); send(target, "pointermove", more); });
const leave = (target) => view.act(() => { send(target, "pointerout", { relatedTarget: document.body }); });
const wait = (t, ms) => view.act(() => { t.mock.timers.tick(ms); });
const button = (label, name, props = {}) => h(HoverTip, { label, key: name, ...props },
  h("button", { type: "button", id: name, ...props.button }, name));
async function show(...children) {
  view = await render(h("div", null, ...children));
  for (const element of view.container.querySelectorAll("button")) setRect(element, { left: 20, top: 200, width: 24, height: 24 });
  return (name) => view.container.querySelector(`#${name}`);
}

describe("HoverTip", () => {
  test("a control at rest is only itself; its tip comes after the dwell and names it", async (t) => {
    const at = await show(button(h(TipBody, { title: "Copy", detail: "The whole reply" }), "copy"));
    const copy = at("copy");
    assert.equal(copy.getAttribute("data-state"), "closed");
    assert.equal(copy.hasAttribute("aria-describedby"), false);
    await enter(copy);
    await wait(t, HOVER_TIP_DELAY_MS - 1);
    assert.equal(tip(), null);
    await wait(t, 1);
    assert.match(tip().textContent, /Copy.*The whole reply/);
    assert.equal(tip().getAttribute("data-state"), "delayed-open");
    assert.equal(copy.getAttribute("data-state"), "delayed-open");
    assert.equal(document.getElementById(copy.getAttribute("aria-describedby")), tip());
    assert.equal(tip().getAttribute("role"), "tooltip");
    assert.equal(at("copy"), copy, "the control is not mounted again");
  });

  test("a press, a click and a lost focus close it; within 300 ms it comes back without the dwell", async (t) => {
    const at = await show(button("Copy", "copy"));
    const copy = at("copy");
    await enter(copy);
    await wait(t, HOVER_TIP_DELAY_MS);
    await view.act(() => { send(copy, "pointerdown"); });
    assert.equal(copy.getAttribute("data-state"), "closed");
    assert.equal(copy.hasAttribute("aria-describedby"), false);
    await view.act(() => { send(document, "pointerup"); });
    await leave(copy);
    await enter(copy);
    assert.equal(copy.getAttribute("data-state"), "instant-open");
    await view.act(() => { copy.click(); });
    assert.equal(copy.getAttribute("data-state"), "closed");
    await leave(copy);
    await wait(t, 300);
    await enter(copy);
    assert.equal(copy.getAttribute("data-state"), "closed");
  });

  test("leaving before the dwell ends shows nothing", async (t) => {
    const at = await show(button("Copy", "copy"));
    await enter(at("copy"));
    await wait(t, HOVER_TIP_DELAY_MS / 2);
    await leave(at("copy"));
    await wait(t, HOVER_TIP_DELAY_MS);
    assert.equal(tip(), null);
  });

  test("focus shows it only under the pointer, and a finger never does", async (t) => {
    const at = await show(button("Copy", "copy"));
    const copy = at("copy");
    await view.act(() => { send(copy, "focusin"); });
    assert.equal(tip(), null);
    await enter(copy, { pointerType: "touch" });
    await view.act(() => { send(copy, "focusin"); });
    await wait(t, HOVER_TIP_DELAY_MS);
    assert.equal(tip(), null);
    await leave(copy);
    await enter(copy);
    await view.act(() => { send(copy, "focusin"); });
    assert.equal(said(), "Copy");
    await view.act(() => { send(copy, "focusout"); });
    assert.equal(copy.getAttribute("data-state"), "closed");
  });

  test("one tip at a time in a window", async (t) => {
    const at = await show(button("One", "one"), button("Two", "two"));
    await enter(at("one"));
    await wait(t, HOVER_TIP_DELAY_MS);
    await enter(at("two"));
    await view.act(() => { send(at("two"), "focusin"); });
    assert.equal(at("one").getAttribute("data-state"), "closed");
    assert.equal(at("two").getAttribute("data-state"), "instant-open");
    await wait(t, 300);
    assert.equal(document.querySelectorAll('[data-slot="tooltip-content"]').length, 1);
    assert.equal(said(), "Two");
  });

  test("not while the control's own menu is open, nor when it is turned off", async (t) => {
    const at = await show(button("Menu", "menu", { button: { "aria-expanded": "true" } }), button("Off", "off", { disabled: true }));
    for (const name of ["menu", "off"]) {
      await enter(at(name));
      await wait(t, HOVER_TIP_DELAY_MS);
      assert.equal(tip(), null, name);
      await leave(at(name));
    }
  });

  test("an open tip follows its text", async (t) => {
    const at = await show(button("Copy", "copy"));
    await enter(at("copy"));
    await wait(t, HOVER_TIP_DELAY_MS);
    await view.rerender(h("div", null, button("Copied", "copy")));
    assert.equal(said(), "Copied");
  });
});
