// WP-3 regression tests:
//   1. Zero hot desktop `:has()` selectors across layout, execution-strip,
//      code-rain, effort-pill, center-pane, browser chrome, and markdown preview.
//   2. `document.hidden` + `visibilitychange` guards across background polling
//      intervals (including `AppWaitingStatus` running its 1s timer only while
//      the popover is open and visible).
//   3. Progressive flat-list windowing in `ChatsPage` (60 rows initial page,
//      IntersectionObserver + Show more loading, reset on filter/sort/search,
//      and full-list search accuracy).
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { installLoader } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

const webRoot = join(dirname(fileURLToPath(import.meta.url)), "../..");
const readWeb = (rel) => readFileSync(join(webRoot, rel), "utf8");

installLoader({
  stubs: {
    "next/link": "import { createElement } from 'react'; export default ({ href, children, prefetch, ...props }) => createElement('a', { href, ...props }, children);",
  },
  replace: {
    "/lib/session-store/index.ts": [
      "export const useSessionStore = (selector) => selector(globalThis.__wp3ChatsStore ?? { conversations: {}, runningTasks: {}, archivedLoaded: true, loadingMoreSessions: false, wsStatus: 'open' });",
      "useSessionStore.getState = () => globalThis.__wp3ChatsStore ?? { conversations: {} };",
      "export const selectRow = () => undefined;",
    ].join("\n"),
    "/lib/tabs/center-tabs-store.ts": [
      "export const useCenterTabs = { getState: () => ({ openSessionTab: () => {} }) };",
    ].join("\n"),
    "/lib/nav/shallow-nav.ts": "export const pushPath = () => {};",
    "/lib/chat/history/reveal-message.ts": "export const openSessionAtMessage = () => {};",
    "/lib/net/ws/session-list-requests.ts": "export const requestMoreSessions = () => {};",
    "/lib/runtime-bridge/session/session-load.ts": "export const sendRuntimeCommand = () => true; export const exclusiveSessionRead = () => false; export const requestSessionLoad = async () => null;",
    "/components/ui/select.tsx": "export const SimpleSelect = () => null;",
  },
});
installDom();
globalThis.HTMLFormElement ??= class {};

const { createElement: h } = await import("react");
const { createDocumentMarkdown } = await import("../../lib/format-utils/document-markdown.ts");
const { ThinkingEffortPill } = await import("../../components/chat/composer/controls/effort/thinking-effort-pill.tsx");
const { AppWaitingStatus } = await import("../../components/chat/messages/execution/app-waiting-status.tsx");
const { useAppActivity } = await import("../../lib/chat/run/app-activity.ts");
const { ChatsPage, FLAT_PAGE_SIZE } = await import("../../components/chats/chats-page.tsx");

test("hot desktop CSS files eliminate all targeted :has() selectors with static equivalents", () => {
  const layout = readWeb("app/styles/base/layout.css");
  const execution = readWeb("app/styles/chat/execution/execution-strip.css");
  const codeRain = readWeb("app/styles/chat/welcome/code-rain-style.css");
  const effort = readWeb("app/styles/chat/composer/effort-pill.css");
  const centerPane = readWeb("app/styles/chat/pane/center-pane.css");
  const browserCss = readWeb("components/center-tabs/browser/browser.module.css");
  const mdPreviewCss = readWeb("components/files/preview/markdown-preview.module.css");

  for (const [name, css] of [
    ["layout.css", layout],
    ["execution-strip.css", execution],
    ["code-rain-style.css", codeRain],
    ["effort-pill.css", effort],
    ["center-pane.css", centerPane],
    ["browser.module.css", browserCss],
    ["markdown-preview.module.css", mdPreviewCss],
  ]) {
    assert.doesNotMatch(css, /:has\(/, `${name} must contain zero :has() selectors`);
  }

  assert.match(layout, /\.app\[data-split\] \.sidebar\[data-rail-closed\]/);
  assert.match(readWeb("components/app-shell.tsx"), /className="app"\s+data-split=/);

  assert.match(execution, /\.tl-step-head\[data-focus-visible="true"\] \.tl-step-act/);
  assert.match(execution, /\.tl-step-body\.is-mcp-app\b/);
  assert.match(execution, /\.tl-step-body\.is-mcp-app\.is-borderless\b/);
  assert.match(execution, /\.tl-step-body\.is-inline-diff\b/);
  assert.match(codeRain, /\.tl-toggle\.has-code-rain \.tl-chev/);
  assert.match(codeRain, /\.tl-toggle\.has-code-rain \.tl-fail/);

  assert.match(effort, /\.composer-bottom-row\[data-effort-expanded="true"\] \.context-stats-label/);
  assert.match(effort, /\.effort-card\[data-field-mode="dark"\] \.effort-slider-track/);
  assert.match(effort, /\.effort-card\[data-field-mode="dark"\] \.effort-fill-surface/);
  assert.match(effort, /\.effort-slider\[data-thumb-focus-visible="true"\] \.effort-handle/);
  assert.match(effort, /\.effort-slider\[data-thumb-focus-visible="true"\] \.effort-thumb-tip/);

  assert.match(centerPane, /\.chat-view-controls\[data-menu-open="true"\]/);
  assert.match(browserCss, /\.webChrome\.hasBookmarks\b/);
  assert.match(mdPreviewCss, /\.document li:global\(\.md-task-item\)/);
  assert.match(mdPreviewCss, /\.document li:global\(\.md-task-checked\)/);

  // Browser pane wrappers wire styles.hasBookmarks via browser-prefs (avoiding bookmark-bar test stub breakage).
  for (const rel of [
    "components/center-tabs/browser/pane/iframe-web-tab-pane.tsx",
    "components/center-tabs/browser/pane/desktop-web-tab-pane.tsx",
    "components/center-tabs/browser/browser-home-page.tsx",
  ]) {
    const src = readWeb(rel);
    assert.match(src, /showBookmarksBar/, `${rel} reads showBookmarksBar preference`);
    assert.match(src, /subscribeBrowserPrefs/, `${rel} subscribes to browser prefs`);
    assert.match(src, /styles\.hasBookmarks/, `${rel} applies styles.hasBookmarks`);
  }
});

test("ThinkingEffortPill mirrors data-effort-expanded onto .composer-bottom-row while inline-open", async () => {
  const draw = (expanded) =>
    h("div", { id: "chatView" },
      h("div", { className: "composer-bottom-row" },
        h(ThinkingEffortPill, {
          expanded,
          onToggle: () => {},
          value: "low",
          onChange: () => {},
          options: [{ value: "low", label: "Low" }, { value: "high", label: "High" }],
        }),
      ),
    );
  const view = await render(draw(false));
  const row = () => view.container.querySelector(".composer-bottom-row");
  assert.equal(row().getAttribute("data-effort-expanded"), null);
  await view.rerender(draw(true));
  assert.equal(row().getAttribute("data-effort-expanded"), "true");
  await view.rerender(draw(false));
  assert.equal(row().getAttribute("data-effort-expanded"), null);
  await view.unmount();
});

test("createDocumentMarkdown emits static md-task-item and md-task-checked classes on task list items", () => {
  const md = createDocumentMarkdown();
  const html = md.parse("- [ ] todo\n- [x] done\n- plain\n\n- [x] loose\n\n  body", { breaks: true, async: false });
  assert.match(html, /<li class="md-task-item">.*todo/s);
  assert.match(html, /<li class="md-task-item md-task-checked">.*done/s);
  assert.match(html, /<li>.*plain/s);
  assert.match(html, /<li class="md-task-item md-task-checked">.*loose/s);
});

test("AppWaitingStatus runs its 1s timer only while popover is open and document is visible", async () => {
  const origSetInterval = globalThis.setInterval;
  const origClearInterval = globalThis.clearInterval;
  const activeTimers = new Map();
  let nextId = 1;
  let hidden = false;
  Object.defineProperty(document, "hidden", { configurable: true, get: () => hidden });
  globalThis.setInterval = (fn, ms) => {
    const id = nextId++;
    activeTimers.set(id, { fn, ms });
    return id;
  };
  globalThis.clearInterval = (id) => {
    activeTimers.delete(id);
  };
  const sessionId = "wp3-waiting-session";
  useAppActivity.setState({
    bySession: {
      [sessionId]: {
        state: "waiting",
        tasks: [{ id: "t1", kind: "timer", label: "Timer", ends_at: Date.now() / 1000 + 120 }],
      },
    },
  });

  const view = await render(h(AppWaitingStatus, { sessionId }));
  try {
    assert.equal(activeTimers.size, 0, "closed popover schedules 0 background intervals");

    const toggle = view.container.querySelector("button[aria-expanded]");
    assert.ok(toggle);
    await view.act(() => toggle.click());
    assert.equal(activeTimers.size, 1, "opening popover starts the 1s timer");

    // Hiding the document stops the timer immediately.
    hidden = true;
    await view.act(() => { document.dispatchEvent(new Event("visibilitychange")); });
    assert.equal(activeTimers.size, 0, "hidden document pauses AppWaitingStatus interval");

    // Becoming visible again resumes immediately.
    hidden = false;
    await view.act(() => { document.dispatchEvent(new Event("visibilitychange")); });
    assert.equal(activeTimers.size, 1, "visible document resumes AppWaitingStatus interval");

    // Closing popover tears down the interval.
    await view.act(() => toggle.click());
    assert.equal(activeTimers.size, 0, "closing popover clears the interval");
  } finally {
    await view.unmount();
    globalThis.setInterval = origSetInterval;
    globalThis.clearInterval = origClearInterval;
    delete document.hidden;
    useAppActivity.setState({ bySession: {} });
  }
});

test("all targeted background polling intervals guard on document.hidden and refresh on visibilitychange", () => {
  const files = [
    "components/chat/messages/execution/app-waiting-status.tsx",
    "components/files/surfaces/office-surface.tsx",
    "components/settings/devices/access-section.tsx",
    "components/settings/sections/backup-settings.tsx",
    "components/settings/sections/storage-settings.tsx",
    "components/settings/third-party-harnesses/index.tsx",
    "components/chat/compare/comparison-columns.tsx",
    "components/chat/composer/environment-row/chips/preview-chip.tsx",
  ];
  for (const rel of files) {
    const src = readWeb(rel);
    assert.match(src, /document\.hidden/, `${rel} must guard interval ticks on document.hidden`);
    assert.match(src, /addEventListener\("visibilitychange"/, `${rel} must refresh on visibilitychange`);
    assert.match(src, /removeEventListener\("visibilitychange"/, `${rel} must clean up visibilitychange listener`);
  }
});

test("ChatsPage progressively windows flat lists (60 initial, auto-load on intersection, reset on filter/search, full search)", async () => {
  const origIO = globalThis.IntersectionObserver;
  const observers = [];
  globalThis.IntersectionObserver = class {
    constructor(cb) {
      this.cb = cb;
      this.targets = new Set();
      observers.push(this);
    }
    observe(el) { this.targets.add(el); }
    disconnect() { this.targets.clear(); }
  };

  const now = Math.floor(Date.now() / 1000);
  const conversations = {};
  for (let i = 0; i < 150; i++) {
    const pad = String(i).padStart(3, "0");
    conversations[`chat-${pad}`] = {
      id: `chat-${pad}`,
      title: i === 149 ? "Needle final conversation" : `Today chat ${pad}`,
      created_at: now - i,
      updated_at: now - i,
    };
  }
  globalThis.__wp3ChatsStore = {
    conversations,
    runningTasks: {},
    archivedLoaded: true,
    loadingMoreSessions: false,
    wsStatus: "open",
  };

  const view = await render(h(ChatsPage, { rail: true }));
  try {
    // Switch from grouped "All chats" into flat "Today" filter (150 items).
    const todayNav = [...view.container.querySelectorAll("button")].find((b) => b.textContent.includes("Today") && b.textContent.includes("150"));
    assert.ok(todayNav, "Today nav filter exists with full count 150");
    await view.act(() => todayNav.click());

    const rowCount = () =>
      [...view.container.querySelectorAll("button")].filter((b) => /Today chat \d+|Needle final conversation/.test(b.textContent)).length;

    assert.equal(FLAT_PAGE_SIZE, 60);
    assert.equal(rowCount(), 60, "flat mode initially renders only the first 60 rows");
    const moreSlot = () => view.container.querySelector("[data-flat-chats-more]");
    assert.ok(moreSlot(), "sentinel + Show more button rendered when more rows remain");
    assert.match(moreSlot().textContent, /Show more \(90 remaining\)/);

    // IntersectionObserver auto-loads the next 60 rows -> 120.
    const activeObs = observers.find((o) => o.targets.has(moreSlot()));
    assert.ok(activeObs, "IntersectionObserver observes the flat list sentinel");
    await view.act(() => { activeObs.cb([{ isIntersecting: true, target: moreSlot() }]); });
    assert.equal(rowCount(), 120, "intersection loads next page of 60 rows");
    assert.match(moreSlot().textContent, /Show more \(30 remaining\)/);

    // Clicking Show more loads the remaining 30 rows -> 150 and hides sentinel.
    await view.act(() => moreSlot().querySelector("button").click());
    assert.equal(rowCount(), 150, "Show more loads remaining rows");
    assert.equal(moreSlot(), null, "sentinel unmounts once all rows are shown");

    // Searching still matches item #149 beyond the initial 60-row window,
    // and clearing search resets the flat window back to 60 rows cleanly.
    await view.rerender(h(ChatsPage, { rail: true, query: "Needle final" }));
    assert.equal(rowCount(), 1, "search matches row beyond initial page");
    assert.match(view.container.textContent, /Needle final conversation/);

    await view.rerender(h(ChatsPage, { rail: true, query: "" }));
    assert.equal(rowCount(), 60, "clearing search resets flat window back to 60 rows");
  } finally {
    await view.unmount();
    globalThis.IntersectionObserver = origIO;
    delete globalThis.__wp3ChatsStore;
  }
});
