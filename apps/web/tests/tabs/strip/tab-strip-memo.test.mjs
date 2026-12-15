/**
 * The strip redraws only the tabs whose own props changed: activating a tab
 * among many renders the two tabs whose `active` flipped, not every tab, and
 * the handlers the tabs hold still reach the strip's current state. (Each
 * of the two renders at most twice: the activation, then the roving focus
 * stop following it.)
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { installLoader } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

installLoader({
  stubs: {
    "@/components/animated-icons": [
      "import { forwardRef, createElement } from 'react';",
      "const Icon = forwardRef(() => createElement('svg'));",
      "export const ChromeIcon = Icon, FeatherIcon = Icon, MessageCircleIcon = Icon;",
    ].join("\n"),
    "@/components/files/file-type-icon": "export const FileTypeIcon = () => null;",
    "@/components/applications/application-glyph": "export const ApplicationTabGlyph = () => null;",
  },
  replace: {
    "/components/center-tabs/browser/toolbar/page-navigation": "export const PageNavigation = () => null;",
    "/components/center-tabs/strip/main-menu.tsx": "export const MainMenu = () => null;",
    // Called once per TabItem render: the render counter.
    "/components/center-tabs/pages/route-page-icon.tsx":
      "export function routePageIcon() { globalThis.__tabRenders = (globalThis.__tabRenders ?? 0) + 1; return null; }",
  },
});
installDom({ pathname: "/chat" });
window.Element.prototype.animate = () => ({ finished: Promise.resolve(), cancel() {} });
globalThis.CSS = { escape: (value) => String(value).replaceAll(":", "\\:") };

const { createElement: h } = await import("react");
const { CenterTabStrip } = await import("../../../components/center-tabs/strip/center-tab-strip.tsx");
const { useCenterTabs } = await import("../../../lib/tabs/center-tabs-store.ts");
const { afterNextPaint } = await import("../../../lib/nav/after-paint.ts");
/** A click lights its tab at once and switches to it once that frame is
 *  painted: wait for the frame after it. */
const painted = () => new Promise((resolve) => afterNextPaint(resolve));

const web = (id) => ({ id: `w:${id}`, kind: "web", title: `Page ${id}`, url: `https://p${id}.test/` });

test("activating one of 60 tabs renders only the two tabs that changed", async () => {
  const tabs = Array.from({ length: 60 }, (_, index) => web(index));
  useCenterTabs.setState({ tabs, groups: [], activeId: tabs[0].id });
  const view = await render(h(CenterTabStrip));
  try {
    assert.equal(view.container.querySelectorAll('[role="tab"]').length, 60, "every tab is drawn");
    globalThis.__tabRenders = 0;
    await view.act(() => useCenterTabs.setState({ activeId: tabs[30].id }));
    assert.ok(globalThis.__tabRenders <= 4, `rendered ${globalThis.__tabRenders} tabs`);
    const selected = [...view.container.querySelectorAll('[role="tab"][aria-selected="true"]')];
    assert.deepEqual(selected.map((tab) => tab.dataset.tabId), [tabs[30].id]);

    // A memoized tab's click still activates through the strip's newest state.
    globalThis.__tabRenders = 0;
    const target = view.container.querySelector(`[data-tab-id="${tabs[45].id}"]`).parentElement;
    await view.act(() => { target.dispatchEvent(new window.Event("click", { bubbles: true })); });
    const lit = [...view.container.querySelectorAll('[role="tab"][aria-selected="true"]')];
    assert.deepEqual(lit.map((tab) => tab.dataset.tabId), [tabs[45].id], "the tab lights in the click's own render");
    await view.act(painted);
    assert.equal(useCenterTabs.getState().activeId, tabs[45].id);
    assert.ok(globalThis.__tabRenders <= 4, `rendered ${globalThis.__tabRenders} tabs`);
  } finally {
    await view.unmount();
  }
});
