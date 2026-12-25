/**
 * Searchable tab-list dropdown (components/center-tabs/strip/tab-list-menu.tsx)
 * in both browser popover mode and desktop top-layer overlay mode.
 */
import assert from "node:assert/strict";
import { describe, test } from "node:test";
import { installLoader, STUBS } from "../../_support/load.mjs";
import { installDom, render, setRect } from "../../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/components/animated-icons": [
      "import { forwardRef, createElement } from 'react';",
      "const Icon = forwardRef((props, ref) => createElement('svg'));",
      "export const ChromeIcon = Icon, FeatherIcon = Icon, MessageCircleIcon = Icon;",
    ].join("\n"),
    "@/components/files/file-type-icon": "export const FileTypeIcon = () => null;",
    "@/components/applications/application-glyph": "export const ApplicationTabGlyph = () => null;",
    "@/components/center-tabs/pages/route-page-icon": "export const routePageIcon = () => null;",
  },
});
installDom({ pathname: "/chat" });

const { createElement: h } = await import("react");
const { centerTabStripEntries } = await import("../../../lib/tabs/center-tab-groups.ts");
const { TabListMenu } = await import("../../../components/center-tabs/strip/tab-list-menu.tsx");

const sampleTabs = [
  { id: "b:machines", kind: "builtin", page: "browser", title: "Machines", navigationRoute: "/settings/machines" },
  { id: "s:harness", kind: "session", title: "Harness 架构", sessionId: "harness" },
  { id: "f:config", kind: "file", title: "config.yaml", path: "/tmp/config.yaml" },
];
const sampleEntries = centerTabStripEntries({
  tabIds: sampleTabs.map((t) => t.id),
  groups: [],
});

describe("TabListMenu", () => {
  test("browser mode opens, separates overflowed tabs, filters by search, activates and closes inline", async () => {
    delete window.openprogramDesktop;
    const activated = [];
    const closed = [];
    const overflow = new Set(["tab:f:config"]);

    const view = await render(
      h(TabListMenu, {
        entries: sampleEntries,
        tabs: sampleTabs,
        activeId: "s:harness",
        overflowEntryIds: overflow,
        onActivate: (tab) => activated.push(tab.id),
        onCloseTab: (_e, tab) => closed.push(tab.id),
        onCloseTabs: () => {},
      }),
    );

    try {
      const toggle = view.container.querySelector("[data-tab-list-toggle]");
      assert.ok(toggle);
      assert.equal(toggle.textContent.trim(), "1");
      setRect(toggle, { left: 700, right: 728, top: 6, bottom: 34, width: 28, height: 28 });

      await view.act(() => toggle.click());
      assert.equal(
        view.container.querySelector('[role="menu"]'),
        null,
        "popover portals out of the tab strip so no sibling jumps .tabListBtn",
      );
      const menu = document.body.querySelector('[role="menu"]');
      assert.ok(menu, "popover opens in browser mode");
      assert.ok(menu.textContent.includes("Hidden tabs"));
      assert.ok(menu.textContent.includes("Open tabs"));

      const rows = [...menu.querySelectorAll('[role="menuitemradio"]')];
      assert.equal(rows.length, 3);
      assert.match(rows[0].textContent, /config\.yaml/);

      // Filter by search query
      const input = menu.querySelector("input");
      assert.ok(input);
      await view.act(() => {
        const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value").set;
        setter.call(input, "Machines");
        input.dispatchEvent(new window.Event("input", { bubbles: true }));
      });
      const filteredRows = [...menu.querySelectorAll('[role="menuitemradio"]')];
      assert.equal(filteredRows.length, 1);
      assert.match(filteredRows[0].textContent, /Machines/);

      // Close inline without dismissing the popover
      const closeBtn = filteredRows[0].querySelector("button");
      assert.ok(closeBtn);
      await view.act(() => closeBtn.click());
      assert.deepEqual(closed, ["b:machines"]);
      assert.ok(document.body.querySelector('[role="menu"]'), "popover remains open after inline close");

      // Select row to activate and dismiss
      await view.act(() => filteredRows[0].click());
      assert.deepEqual(activated, ["b:machines"]);
      assert.equal(document.body.querySelector('[role="menu"]'), null, "popover closes after selecting a tab");

      // Re-open and dismiss with Escape
      await view.act(() => toggle.click());
      assert.ok(document.body.querySelector('[role="menu"]'));
      await view.act(() => {
        window.dispatchEvent(
          Object.assign(new window.Event("keydown", { bubbles: true, cancelable: true }), {
            key: "Escape",
          }),
        );
      });
      assert.equal(document.body.querySelector('[role="menu"]'), null);
    } finally {
      await view.unmount();
    }
  });

  test("desktop mode opens top-layer overlay, updates items on close, and activates via mainMenu.onAction", async () => {
    const opened = [];
    const updated = [];
    let closedCount = 0;
    let actionListener = null;
    let closedListener = null;
    window.openprogramDesktop = {
      mainMenu: {
        open: (opts) => opened.push(opts),
        updateItems: (items) => updated.push(items),
        close: () => {
          closedCount += 1;
          closedListener?.();
        },
        onAction: (cb) => {
          actionListener = cb;
          return () => { actionListener = null; };
        },
        onClosed: (cb) => {
          closedListener = cb;
          return () => { closedListener = null; };
        },
      },
    };

    const activated = [];
    const closed = [];
    const view = await render(
      h(TabListMenu, {
        entries: sampleEntries,
        tabs: sampleTabs,
        activeId: "b:machines",
        overflowEntryIds: new Set(["tab:s:harness"]),
        onActivate: (tab) => activated.push(tab.id),
        onCloseTab: (_e, tab) => closed.push(tab.id),
        onCloseTabs: () => {},
      }),
    );

    try {
      const toggle = view.container.querySelector("[data-tab-list-toggle]");
      setRect(toggle, { left: 820, right: 848, top: 6, bottom: 34, width: 28, height: 28 });

      await view.act(() => toggle.click());
      assert.equal(opened.length, 1);
      assert.equal(opened[0].anchor.align, "end");
      assert.equal(opened[0].anchor.right, 848);
      assert.equal(opened[0].items[0].searchPlaceholder, "Search tabs...");
      assert.equal(opened[0].items[0].id, "tablist:activate:tab:s:harness");
      assert.equal(opened[0].items[0].closeId, "tablist:close:tab:s:harness");

      // Closing a tab via overlay action fires onCloseTab
      await view.act(() => actionListener("tablist:close:tab:f:config"));
      assert.deepEqual(closed, ["f:config"]);

      // Re-rendering with fewer tabs pushes updateItems while desktop menu is open
      const remainingTabs = sampleTabs.slice(0, 2);
      const remainingEntries = centerTabStripEntries({ tabIds: remainingTabs.map((t) => t.id), groups: [] });
      await view.rerender(
        h(TabListMenu, {
          entries: remainingEntries,
          tabs: remainingTabs,
          activeId: "b:machines",
          overflowEntryIds: new Set(),
          onActivate: (tab) => activated.push(tab.id),
          onCloseTab: (_e, tab) => closed.push(tab.id),
          onCloseTabs: () => {},
        }),
      );
      assert.equal(updated.length, 1);
      assert.equal(updated[0].length, 2);

      // Activating via overlay action fires onActivate
      await view.act(() => actionListener("tablist:activate:tab:s:harness"));
      assert.deepEqual(activated, ["s:harness"]);

      // Simulate overlay close
      await view.act(() => closedListener());
      await view.act(() => toggle.click());
      assert.equal(opened.length, 2);
      await view.act(() => toggle.click());
      assert.equal(closedCount, 1);
    } finally {
      delete window.openprogramDesktop;
      await view.unmount();
    }
  });

  test("live overflow count syncs into aria-label before opening and popover starts with no highlighted row (CHAT-12)", async () => {
    delete window.openprogramDesktop;
    let overflow = new Set(["tab:f:config", "tab:b:machines"]);
    const listeners = new Set();

    const view = await render(
      h(TabListMenu, {
        entries: sampleEntries,
        tabs: sampleTabs,
        activeId: "s:harness",
        getOverflowEntryIds: () => overflow,
        subscribeOverflow: (fn) => {
          listeners.add(fn);
          return () => listeners.delete(fn);
        },
        onActivate: () => {},
        onCloseTab: () => {},
        onCloseTabs: () => {},
      }),
    );

    try {
      const toggle = view.container.querySelector("[data-tab-list-toggle]");
      assert.ok(toggle);
      assert.equal(toggle.getAttribute("aria-label"), "Search tabs (2 hidden)");
      assert.equal(toggle.getAttribute("data-tip"), "Search tabs (2 hidden)");

      // Live overflow change updates aria-label while the popover is still closed.
      overflow = new Set(["tab:f:config"]);
      await view.act(() => {
        for (const fn of listeners) fn();
      });
      assert.equal(toggle.getAttribute("aria-label"), "Search tabs (1 hidden)");
      assert.equal(toggle.getAttribute("data-tip"), "Search tabs (1 hidden)");

      // Popover opens with highlighted = -1 (no false active highlight on row 0).
      setRect(toggle, { left: 700, right: 728, top: 6, bottom: 34, width: 28, height: 28 });
      await view.act(() => toggle.click());
      assert.equal(view.container.querySelector('[role="menu"]'), null);
      const menu = document.body.querySelector('[role="menu"]');
      assert.ok(menu);
      const rows = [...menu.querySelectorAll('[role="menuitemradio"]')];
      assert.equal(rows.every((r) => !r.hasAttribute("data-highlighted")), true);

      // ArrowDown activates row 0.
      await view.act(() => {
        window.dispatchEvent(
          Object.assign(new window.Event("keydown", { bubbles: true, cancelable: true }), {
            key: "ArrowDown",
          }),
        );
      });
      assert.equal(rows[0].getAttribute("data-highlighted"), "true");

      // Closed or open, the label follows until no tab is hidden.
      overflow = new Set();
      await view.act(() => {
        for (const fn of listeners) fn();
      });
      assert.equal(toggle.getAttribute("aria-label"), "Search tabs");
      await view.act(() => toggle.click());
      overflow = new Set(["tab:b:machines"]);
      await view.act(() => {
        for (const fn of listeners) fn();
      });
      assert.equal(toggle.getAttribute("aria-label"), "Search tabs (1 hidden)");
    } finally {
      await view.unmount();
    }
  });
});
