/**
 * 120Hz tab strip, pointer drag, store identity, and canvas control guards:
 * verifies zero full-document `*` drag recalc, GPU-composited tab enter/exit
 * and canvas control transitions, preserved `tabs` array identity on `setActive`,
 * zero GPU snapshot readbacks or canvas layout reads during in-strip drags,
 * and pruned off-screen rows in `canvas-transition` ghosts.
 */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { afterEach, describe, test } from "node:test";
import postcss from "postcss";
import { installLoader } from "../../_support/load.mjs";
import { installDom, render, setRect } from "../../_support/dom.mjs";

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
  },
});
installDom({ pathname: "/chat" });
window.Element.prototype.animate = () => ({ finished: Promise.resolve(), cancel() {} });
window.Element.prototype.getAnimations = () => [];
window.Element.prototype.setPointerCapture = () => {};
window.Element.prototype.releasePointerCapture = () => {};
globalThis.getComputedStyle = window.getComputedStyle = () => ({
  paddingLeft: "0",
  paddingRight: "0",
  borderRadius: "",
  color: "",
  font: "",
  display: "block",
  getPropertyValue: () => "12",
});
globalThis.CSS = { escape: (value) => String(value).replaceAll(":", "\\:") };

const { createElement: h } = await import("react");
const { CenterTabStrip } = await import("../../../components/center-tabs/strip/center-tab-strip.tsx");
const { useCenterTabs } = await import("../../../lib/tabs/center-tabs-store.ts");
const { dragCoordinator, DRAG_START_THRESHOLD_PX } = await import("../../../lib/tabs/transfer/tab-drag-coordinator.ts");
const { captureCanvasTransition, playCanvasTransition } = await import("../../../lib/tabs/canvas/canvas-transition.ts");

const read = (rel) => readFileSync(new URL(`../../../${rel}`, import.meta.url), "utf8");
const web = (id) => ({ id: `w:${id}`, kind: "web", title: id.toUpperCase(), url: `https://${id}.test/` });
const flush = () => new Promise((resolve) => setTimeout(resolve, 0));

function keyframeProps(cssText, name) {
  const props = new Set();
  postcss.parse(cssText).walkAtRules("keyframes", (atRule) => {
    if (atRule.params !== name) return;
    atRule.walkDecls((decl) => props.add(decl.prop));
  });
  return props;
}

function ruleDecls(cssText, selector) {
  const out = [];
  postcss.parse(cssText).walkRules((rule) => {
    if (!rule.selectors?.includes(selector)) return;
    rule.walkDecls((decl) => out.push([decl.prop, decl.value]));
  });
  return out;
}

describe("CSS compositor & containment invariants", () => {
  test("canvas-drag.css scopes drag-region suppression instead of matching *", () => {
    const css = read("app/styles/base/canvas-drag.css");
    assert.doesNotMatch(css, /html\[data-canvas-dragging\]\s*\*/);
    assert.match(css, /html\[data-canvas-dragging\]\s+\.desktop-tab-row/);
    assert.match(css, /html\[data-canvas-dragging\]\s+\[data-center-tab-strip\]/);
    assert.match(css, /html\[data-canvas-dragging\]\s+\[data-live-control-strip\]/);
    assert.match(css, /\.canvas-drop-preview\s*\{[^}]*contain:\s*layout style;/s);
  });

  test("tabEnter & tabExit keyframes use compositor properties only, with .tabsFlow containment", () => {
    const css = read("components/center-tabs/strip/tab-strip.module.css");
    for (const name of ["tabEnter", "tabExit"]) {
      const props = keyframeProps(css, name);
      assert.ok(props.has("clip-path"), `${name} uses clip-path`);
      assert.ok(props.has("opacity"), `${name} uses opacity`);
      for (const forbidden of ["flex-basis", "min-width", "max-width", "width", "padding-left", "padding-right"]) {
        assert.equal(props.has(forbidden), false, `${name} must not animate layout property ${forbidden}`);
      }
    }
    const flowDecls = ruleDecls(css, ".tabsFlow");
    assert.ok(flowDecls.some(([prop, val]) => prop === "contain" && val === "layout style"));
    const dragDecls = ruleDecls(css, '.tab[data-pointer-drag="true"]');
    assert.ok(dragDecls.some(([prop, val]) => prop === "will-change" && val === "transform"));
  });

  test("canvas controls & overview zone avoid layout transitions on lights, dividers and drop zone", () => {
    const controlsCss = read("components/center-tabs/canvas/canvas-controls.module.css");
    const lightsTransition = ruleDecls(controlsCss, ".lights").find(([p]) => p === "transition")?.[1] ?? "";
    assert.doesNotMatch(lightsTransition, /\bgap\b/);
    const lightTransition = ruleDecls(controlsCss, ".light").find(([p]) => p === "transition")?.[1] ?? "";
    assert.doesNotMatch(lightTransition, /\b(width|height)\b/);
    const dividerTransition = ruleDecls(controlsCss, ".divider::after").find(([p]) => p === "transition")?.[1] ?? "";
    assert.doesNotMatch(dividerTransition, /\b(width|height)\b/);
    assert.match(dividerTransition, /\btransform\b/);
    assert.ok(ruleDecls(controlsCss, ".handle").some(([p, v]) => p === "contain" && v === "layout style"));

    const overviewCss = read("components/center-tabs/canvas/canvas-overview.module.css");
    const zoneTransition = ruleDecls(overviewCss, ".zone").find(([p]) => p === "transition")?.[1] ?? "";
    assert.doesNotMatch(zoneTransition, /\b(left|top)\b/);
    assert.match(zoneTransition, /\btransform\b/);
  });
});

describe("tab store activation identity fast-path", () => {
  test("setActive preserves tabs and groups references for plain tab switches", () => {
    const tabs = [web("a"), web("b"), web("c")];
    useCenterTabs.setState({ tabs, groups: [], activeId: "w:a", splitWebTabId: null });
    const beforeTabs = useCenterTabs.getState().tabs;
    const beforeGroups = useCenterTabs.getState().groups;

    useCenterTabs.getState().setActive("w:b");
    assert.equal(useCenterTabs.getState().activeId, "w:b");
    assert.equal(useCenterTabs.getState().tabs, beforeTabs, "tabs array identity stays stable");
    assert.equal(useCenterTabs.getState().groups, beforeGroups, "groups array identity stays stable");
  });

  test("setActive inside a visible split group preserves tabs identity while updating focusedId", () => {
    const tabs = [web("a"), web("b"), web("c")];
    const group = { id: "g1", memberIds: ["w:a", "w:b"], visibleIds: ["w:a", "w:b"], focusedId: "w:a" };
    useCenterTabs.setState({ tabs, groups: [group], activeId: "w:a", splitWebTabId: null });
    const beforeTabs = useCenterTabs.getState().tabs;

    useCenterTabs.getState().setActive("w:b");
    assert.equal(useCenterTabs.getState().activeId, "w:b");
    assert.equal(useCenterTabs.getState().tabs, beforeTabs, "tabs array identity stays stable in split focus switch");
    assert.equal(useCenterTabs.getState().groups[0].focusedId, "w:b");
  });
});

describe("in-strip drag defers snapshot readbacks and avoids canvas layout reads", () => {
  let view;
  let canvasRoot;

  afterEach(async () => {
    await view?.act(async () => window.dispatchEvent(new window.Event("pointercancel")));
    await view?.unmount();
    view = undefined;
    canvasRoot?.remove();
    canvasRoot = undefined;
    dragCoordinator.clear();
    delete window.openprogramDesktop;
  });

  test("in-strip reorder triggers zero captureRegion calls and zero [data-canvas-root] rect reads", async () => {
    let captureCalls = 0;
    let canvasRectReads = 0;
    window.openprogramDesktop = {
      windowId: "main",
      captureRegion: async () => { captureCalls += 1; return "data:image/jpeg;base64,AA"; },
      tabTransfer: {
        prepare: () => "tok",
        cancel: async () => true,
        windowAtCursor: async () => null,
      },
      webTab: {},
    };
    canvasRoot = document.createElement("div");
    canvasRoot.setAttribute("data-canvas-root", "");
    canvasRoot.getBoundingClientRect = () => {
      canvasRectReads += 1;
      return { left: 0, top: 40, width: 1000, height: 600, right: 1000, bottom: 640 };
    };
    const pane = document.createElement("div");
    pane.setAttribute("data-canvas-content", "w:a");
    Object.defineProperty(pane, "offsetWidth", { value: 1000, configurable: true });
    Object.defineProperty(pane, "offsetHeight", { value: 600, configurable: true });
    setRect(pane, { left: 0, top: 40, width: 1000, height: 600 });
    canvasRoot.append(pane);
    document.body.append(canvasRoot);

    useCenterTabs.setState({ tabs: [web("a"), web("b"), web("c")], groups: [], activeId: "w:a" });
    view = await render(h(CenterTabStrip));
    const strip = view.container.querySelector("[data-center-tab-strip]");
    setRect(strip, { left: 0, top: 0, width: 1000, height: 40 });
    const flow = strip.querySelector('[role="tablist"]');
    setRect(flow, { left: 0, top: 4, width: 900, height: 32 });
    flow.getClientRects = () => [{}];
    Object.defineProperty(flow, "clientWidth", { value: 600, configurable: true });
    [...flow.children].forEach((child, i) => setRect(child, { left: i * 108, top: 4, width: 100, height: 32 }));

    const fire = (target, type, x, y) => {
      const ev = new window.Event(type, { bubbles: true, cancelable: true });
      Object.assign(ev, { button: 0, buttons: type === "pointerup" ? 0 : 1, pointerId: 3, clientX: x, clientY: y, screenX: x, screenY: y });
      target.dispatchEvent(ev);
    };
    const tabB = strip.querySelector('[role="tab"][data-tab-id="w:b"]').parentElement;
    await view.act(async () => fire(tabB, "pointerdown", 150, 20));
    for (const x of [150 + DRAG_START_THRESHOLD_PX, 180, 210, 240]) {
      await view.act(async () => fire(window, "pointermove", x, 20));
      await view.act(flush);
    }
    assert.equal(canvasRectReads, 0, "in-strip drag never reads [data-canvas-root] geometry");
    assert.equal(captureCalls, 0, "in-strip drag never triggers GPU pane snapshot readbacks");

    // Dragging outside the strip band snapshots [data-canvas-root] once and caches it.
    for (const y of [200, 240, 280]) {
      await view.act(async () => fire(window, "pointermove", 240, y));
      await view.act(flush);
    }
    assert.equal(canvasRectReads, 1, "canvas root rect is snapshotted once when leaving the strip");
  });
});

describe("canvas-transition ghost pruning", () => {
  test("prunes off-screen rows from long .chat-messages panes without mutating live DOM", () => {
    const root = document.createElement("div");
    root.setAttribute("data-canvas-root", "");
    setRect(root, { left: 0, top: 0, width: 1000, height: 600 });
    const paneA = document.createElement("div");
    paneA.setAttribute("data-center-tab-id", "a");
    setRect(paneA, { left: 0, top: 0, width: 500, height: 600 });
    const paneB = document.createElement("div");
    paneB.setAttribute("data-center-tab-id", "b");
    setRect(paneB, { left: 500, top: 0, width: 500, height: 600 });
    const area = document.createElement("div");
    area.className = "chat-area";
    Object.defineProperty(area, "scrollTop", { value: 3000, writable: true, configurable: true });
    Object.defineProperty(area, "clientHeight", { value: 600, configurable: true });
    const messages = document.createElement("div");
    messages.className = "chat-messages";
    Object.defineProperty(messages, "scrollHeight", { value: 6000, configurable: true });
    for (let i = 0; i < 60; i++) {
      const msg = document.createElement("div");
      msg.className = "message";
      msg.id = `msg-${i}`;
      msg.textContent = `Message ${i}`;
      Object.defineProperty(msg, "offsetTop", { value: i * 100, configurable: true });
      Object.defineProperty(msg, "offsetHeight", { value: 100, configurable: true });
      messages.append(msg);
    }
    area.append(messages);
    paneB.append(area);
    root.append(paneA, paneB);
    document.body.append(root);

    try {
      captureCanvasTransition();
      assert.equal(messages.children.length, 60, "live DOM is never mutated during capture");
      paneB.remove();
      setRect(paneA, { left: 0, top: 0, width: 1000, height: 600 });
      playCanvasTransition();
      const ghost = root.querySelector("[data-canvas-ghost]");
      assert.ok(ghost, "ghost pane is mounted");
      const clonedMessages = ghost.querySelectorAll(".message");
      assert.ok(clonedMessages.length > 0 && clonedMessages.length < 25,
        `expected pruned visible rows, got ${clonedMessages.length}`);
      assert.equal(ghost.querySelector("[id]"), null, "all ids stripped from pruned ghost");
      assert.equal(ghost.querySelector(".chat-area").scrollTop, 3000, "scroll offset preserved");
    } finally {
      root.remove();
    }
  });
});
