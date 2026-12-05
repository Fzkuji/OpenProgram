import assert from "node:assert/strict";
import { describe, test } from "node:test";

import { installLoader } from "../_support/load.mjs";
import { installDom, render, setRect } from "../_support/dom.mjs";

installLoader();
installDom({ media: (query) => query === "(hover: hover)" });

const { createElement } = await import("react");
const { ControlTips } = await import("../../components/control-tips.tsx");
const { HOVER_TIP_DELAY_MS } = await import("../../components/ui/tooltip.tsx");

function pointerOver(target, pointerType = "mouse") {
  const event = new window.Event("pointerover", { bubbles: true });
  Object.defineProperty(event, "pointerType", { value: pointerType });
  target.dispatchEvent(event);
}

describe("ControlTips hover delay", () => {
  test("waits HOVER_TIP_DELAY_MS before showing and never carries across controls", async (t) => {
    const origSetTimeout = window.setTimeout;
    const origClearTimeout = window.clearTimeout;
    t.mock.timers.enable({ apis: ["setTimeout"] });
    window.setTimeout = globalThis.setTimeout;
    window.clearTimeout = globalThis.clearTimeout;

    const view = await render(
      createElement(
        "div",
        null,
        createElement(ControlTips),
        createElement("button", { type: "button", "data-tip": "Filter chats" }, "search"),
        createElement("button", { type: "button", "data-tip": "Activity" }, "bell"),
        createElement("div", { id: "plain" }, "plain"),
      ),
    );
    const [searchBtn, bellBtn] = [...view.container.querySelectorAll("button")];
    const plain = view.container.querySelector("#plain");
    setRect(searchBtn, { left: 20, top: 200, width: 24, height: 24 });
    setRect(bellBtn, { left: 52, top: 200, width: 24, height: 24 });

    try {
      // 1. Not immediate and not shown at the old 600ms mark.
      await view.act(() => { pointerOver(searchBtn); });
      assert.equal(document.querySelector('[role="tooltip"]'), null);

      await view.act(() => { t.mock.timers.tick(600); });
      assert.equal(document.querySelector('[role="tooltip"]'), null);

      await view.act(() => { t.mock.timers.tick(HOVER_TIP_DELAY_MS - 600); });
      assert.equal(document.querySelector('[role="tooltip"]')?.textContent, "Filter chats");

      // 2. Moving to the next button hides the current tip and does NOT carry instantaneously.
      await view.act(() => { pointerOver(bellBtn); });
      assert.equal(document.querySelector('[role="tooltip"]'), null);

      await view.act(() => { t.mock.timers.tick(HOVER_TIP_DELAY_MS - 1); });
      assert.equal(document.querySelector('[role="tooltip"]'), null);

      await view.act(() => { t.mock.timers.tick(1); });
      assert.equal(document.querySelector('[role="tooltip"]')?.textContent, "Activity");

      // 3. Moving onto a non-control cancels any pending tip.
      await view.act(() => { pointerOver(searchBtn); });
      await view.act(() => { t.mock.timers.tick(500); });
      await view.act(() => { pointerOver(plain); });
      await view.act(() => { t.mock.timers.tick(HOVER_TIP_DELAY_MS); });
      assert.equal(document.querySelector('[role="tooltip"]'), null);
    } finally {
      await view.unmount();
      t.mock.timers.reset();
      window.setTimeout = origSetTimeout;
      window.clearTimeout = origClearTimeout;
    }
  });
});
