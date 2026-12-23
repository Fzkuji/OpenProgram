import assert from "node:assert/strict";
import test from "node:test";
import { installDom, render } from "../_support/dom.mjs";
import { installLoader, STUBS } from "../_support/load.mjs";

installLoader({ stubs: { "@/lib/i18n": STUBS.i18n } });
installDom();
const { createElement } = await import("react");
const { GroupHeading } = await import("../../components/sidebar/sessions/group-heading.tsx");

test("machine counts inherit digit preferences and stay inside the folding row", async () => {
  let toggles = 0;
  const view = await render(createElement(GroupHeading, {
    name: "Work", count: 112, attention: 21, running: 0, collapsed: false, onToggle: () => { toggles++; },
  }));
  try {
    const count = view.container.querySelector("[data-group-count]");
    const attention = view.container.querySelector("[data-machine-attention]");
    assert.equal(count.textContent, "112");
    assert.equal(attention.textContent, "21");
    assert.ok(!count.closest(".tabular-nums"));
    assert.ok(!attention.closest(".tabular-nums"));
    assert.equal(attention.querySelector('[aria-hidden="true"]').style.width, "7px");
    await view.act(() => attention.click());
    assert.equal(toggles, 1);
  } finally {
    await view.unmount();
  }
});
