// Wave 2-C regression tests (#353 findings #7, #8, #9, #10):
// 1. SessionOverviewPanel: content-visibility:auto on rows, memoized lists,
//    and ControlTips `data-tip` delegation instead of per-row <HoverTip>.
// 2. Right-nav animated SVG icons: pure WAAPI (zero Framer Motion frameloop),
//    React.memo, viewportMoving() gating & mid-flight cancellation, zero resting
//    inline stroke-dasharray/transform mutations, and RightSidebar memo stability.
// 3. Off-screen .msg-slot layout/paint skipping in transcript.css (including
//    #messages-mount > .msg-slot) + cached contain-intrinsic-block-size in
//    message-rows.tsx + permanent content-visibility:auto on [data-held].
// 4. O(1) keybindings/registry.ts dispatch equivalence + zero-reflow guards in
//    tabIsFree() and toolsExpandKeyFree().
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, describe, test } from "node:test";
import { createElement as h, createRef } from "react";
import { JSDOM } from "jsdom";
import postcss from "postcss";
import hasAncestorPlugin from "../../scripts/postcss-has-ancestor.cjs";

import { installLoader, webRoot } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

const root = fileURLToPath(webRoot);
const readWeb = (rel) => readFileSync(join(root, rel), "utf8");

let wsRequests = [];
let mockArtifactsReply = null;

installLoader({
  replace: {
    "/ws-request.ts": `
      export async function wsRequest(action, payload) {
        globalThis.__wave2WsRequests.push({ action, payload });
        return globalThis.__wave2ArtifactsReply ?? {
          session_id: payload?.session_id ?? null,
          project_id: "p1",
          project_path: "/repo",
          outputs: [],
          subagents: [],
          sources: [],
        };
      }
    `,
    "/changes.ts": "export const onReconnected = () => () => {};",
    "/files-shared.ts": `
      export const useCurrentProject = () => ({ id: "p1", path: "/repo" });
    `,
    "/inspect-sub-agent.ts": "export const inspectSubAgent = async () => {};",
    "/disclosure-motion.tsx": `
      import React from "react";
      export function MotionDrawer({ open, children }) {
        return open ? React.createElement("div", { "data-motion-drawer": "open" }, children) : null;
      }
    `,
    "/section-header.tsx": `
      import React from "react";
      export function SectionHeader({ name, onToggle }) {
        return React.createElement("button", { type: "button", "data-section-header": "", onClick: onToggle }, name);
      }
    `,
    "/delayed-skeleton.tsx": "export const DelayedLoading = () => null;",
    "/spinner.tsx": `
      import React from "react";
      export const Turning = ({ children }) => React.createElement("span", null, children);
    `,
    "/badge.tsx": `
      import React from "react";
      export const Badge = ({ children }) => React.createElement("span", { "data-badge": "" }, children);
    `,
    "/button.tsx": `
      import React from "react";
      export const Button = React.forwardRef(({ children, ...props }, ref) =>
        React.createElement("button", { ...props, ref }, children));
    `,
    "/tooltip.tsx": `
      import React from "react";
      export const HOVER_TIP_DELAY_MS = 1500;
      export function HoverTip({ label, children }) {
        globalThis.__wave2HoverTipMounts = (globalThis.__wave2HoverTipMounts || 0) + 1;
        return React.createElement("span", { "data-mock-hover-tip": String(label ?? "") }, children);
      }
      export const TipBody = ({ title }) => React.createElement("span", null, title);
    `,
  },
});
installDom();

globalThis.__wave2WsRequests = wsRequests;
globalThis.__wave2ArtifactsReply = mockArtifactsReply;
globalThis.__wave2HoverTipMounts = 0;

const REACT_MEMO_TYPE = Symbol.for("react.memo");

afterEach(() => {
  document.body.innerHTML = "";
  wsRequests.length = 0;
  globalThis.__wave2ArtifactsReply = null;
  globalThis.__wave2HoverTipMounts = 0;
});

// ---------------------------------------------------------------------------
// 1. SessionOverviewPanel — content-visibility:auto + data-tip delegation
// ---------------------------------------------------------------------------
describe("Wave 2-C #1: SessionOverviewPanel containment and lightweight tooltips", () => {
  test("CSS module applies content-visibility:auto + exact intrinsic row height and scroller containment", () => {
    const css = readWeb("components/right-sidebar/overview/session-overview-panel.module.css");
    assert.match(css, /\.scroller\s*\{[^}]*contain:\s*layout style;/s);
    assert.match(css, /\.sectionList\s*\{[^}]*contain:\s*layout style;/s);
    assert.match(css, /\.row\s*\{[^}]*content-visibility:\s*auto;[^}]*contain-intrinsic-size:\s*auto var\(--ui-list-h,\s*32px\);/s);
  });

  test("150-row overview mounts only 1 HoverTip (Refresh button) and delegates every row tooltip to ControlTips data-tip", async () => {
    const { SessionOverviewPanel } = await import("../../components/right-sidebar/overview/session-overview-panel.tsx");
    const outputs = Array.from({ length: 50 }, (_, i) => ({
      path: `/repo/src/out-${i}.ts`,
      name: `out-${i}.ts`,
      tool: "edit",
    }));
    const subagents = Array.from({ length: 20 }, (_, i) => ({
      id: `sub-${i}`,
      label: `Worker ${i}`,
      status: i % 2 === 0 ? "completed" : "running",
    }));
    const sources = Array.from({ length: 80 }, (_, i) => (
      i % 2 === 0
        ? { kind: "file", target: `/repo/src/src-${i}.ts`, label: `src-${i}.ts`, tool: "read" }
        : { kind: "url", target: `https://example.com/doc-${i}`, label: `Doc ${i}` }
    ));

    globalThis.__wave2ArtifactsReply = {
      session_id: "sess-150",
      project_id: "p1",
      project_path: "/repo",
      outputs,
      subagents,
      sources,
    };

    const view = await render(h(SessionOverviewPanel, { sessionId: "sess-150", active: true }));
    try {
      await new Promise((r) => setTimeout(r, 20));
      const rows = [...view.container.querySelectorAll(".ui-list-item")];
      assert.equal(rows.length, 150, "all 150 rows render with identical visual structure");

      // Zero per-row HoverTip instances — only the single top Refresh button uses HoverTip.
      const hoverTipHosts = view.container.querySelectorAll("[data-mock-hover-tip]");
      assert.equal(hoverTipHosts.length, 1, "only Refresh button mounts HoverTip (not 150 list rows)");

      // Every single row carries data-tip for ControlTips and zero native title attributes.
      for (const row of rows) {
        assert.ok(row.getAttribute("data-tip"), "overview row delegates tooltip via data-tip");
        assert.equal(row.hasAttribute("title"), false, "overview row never uses native title");
      }
      assert.equal(rows[0].getAttribute("data-tip"), "/repo/src/out-0.ts");
      assert.equal(rows[50].getAttribute("data-tip"), "Worker 0");
      assert.equal(rows[70].getAttribute("data-tip"), "/repo/src/src-0.ts");
      assert.equal(rows[71].getAttribute("data-tip"), "https://example.com/doc-1");
    } finally {
      await view.unmount();
    }
  });
});

// ---------------------------------------------------------------------------
// 2. Right-Nav Animated SVG Icons — WAAPI + memo + viewportMoving() gating
// ---------------------------------------------------------------------------
describe("Wave 2-C #2: Right-nav animated SVG icons use WAAPI with zero Framer frameloop", () => {
  test("all 6 right-nav icons are React.memo-wrapped and contain zero Framer motion SVG nodes", async () => {
    const icons1 = readWeb("components/animated-icons/set/icons-1.tsx");
    const icons3 = readWeb("components/animated-icons/set/icons-3.tsx");
    const icons4 = readWeb("components/animated-icons/set/icons-4.tsx");
    const icons5 = readWeb("components/animated-icons/set/icons-5.tsx");
    const rightSidebar = readWeb("components/right-sidebar/right-sidebar.tsx");

    // Verify zero Framer <motion.path> / <motion.polygon> inside the 6 upgraded icons.
    const panelBlockStart = icons1.indexOf("const makePanelLeftIcon =");
    const panelBlockEnd = icons1.indexOf("export const ActivityIcon =", panelBlockStart);
    assert.ok(panelBlockStart >= 0 && panelBlockEnd > panelBlockStart);
    const panelBlock = icons1.slice(panelBlockStart, panelBlockEnd);
    assert.match(panelBlock, /useWaapiIcon\(/, "PanelLeftClose/OpenIcon factory must run via shared WAAPI helper");
    assert.doesNotMatch(panelBlock, /useAnimation\(/, "PanelLeftClose/OpenIcon must not allocate Framer useAnimation()");
    assert.doesNotMatch(panelBlock, /<motion\./, "PanelLeftClose/OpenIcon must not mount Framer <motion.*> SVG elements");

    const extractBody = (src, name) => {
      const start = src.indexOf(`export const ${name} =`);
      assert.ok(start >= 0, `${name} must exist`);
      const end = src.indexOf(`${name}.displayName`, start);
      assert.ok(end > start, `${name}.displayName must exist`);
      return src.slice(start, end);
    };
    for (const [src, name] of [
      [icons1, "ActivityIcon"],
      [icons3, "FolderOpenIcon"],
      [icons4, "BoxIcon"],
      [icons5, "CompassIcon"],
    ]) {
      const body = extractBody(src, name);
      assert.match(body, /useWaapiIcon\(/, `${name} must run via shared WAAPI helper`);
      assert.doesNotMatch(body, /useAnimation\(/, `${name} must not allocate Framer useAnimation()`);
      assert.doesNotMatch(body, /<motion\./, `${name} must not mount Framer <motion.*> SVG elements`);
    }

    // RightSidebar hoists FLIP_X_STYLE and guards event.repeat on Cmd/Ctrl+Alt+B.
    assert.match(rightSidebar, /const FLIP_X_STYLE = \{ transform: "scaleX\(-1\)" \} as const;/);
    assert.doesNotMatch(rightSidebar, /style=\{\{ transform: "scaleX\(-1\)" \}\}/);
    assert.match(rightSidebar, /if \(event\.defaultPrevented \|\| event\.repeat \|\| event\.shiftKey \|\| !event\.altKey\) return;/);

    const { PanelLeftCloseIcon, PanelLeftOpenIcon, ActivityIcon } = await import("../../components/animated-icons/set/icons-1.tsx");
    const { FolderOpenIcon } = await import("../../components/animated-icons/set/icons-3.tsx");
    const { BoxIcon } = await import("../../components/animated-icons/set/icons-4.tsx");
    const { CompassIcon } = await import("../../components/animated-icons/set/icons-5.tsx");

    for (const [name, Icon] of [
      ["PanelLeftCloseIcon", PanelLeftCloseIcon],
      ["PanelLeftOpenIcon", PanelLeftOpenIcon],
      ["ActivityIcon", ActivityIcon],
      ["FolderOpenIcon", FolderOpenIcon],
      ["BoxIcon", BoxIcon],
      ["CompassIcon", CompassIcon],
    ]) {
      assert.equal(Icon.$$typeof, REACT_MEMO_TYPE, `${name} must be wrapped in React.memo`);
    }
  });

  test("WAAPI icons animate on hover, leave 0 resting inline styles, no-op on idle stop, and cancel on viewportMoving()", async () => {
    const { PanelLeftCloseIcon, ActivityIcon } = await import("../../components/animated-icons/set/icons-1.tsx");
    const { FolderOpenIcon } = await import("../../components/animated-icons/set/icons-3.tsx");
    const { BoxIcon } = await import("../../components/animated-icons/set/icons-4.tsx");
    const { CompassIcon } = await import("../../components/animated-icons/set/icons-5.tsx");
    const { setRailSizing } = await import("../../lib/tabs/canvas/rail-motion.ts");

    const origAnimate = window.Element.prototype.animate;
    const animRecords = [];
    window.Element.prototype.animate = function mockAnimate(keyframes, options) {
      const listeners = new Map();
      const record = {
        el: this,
        keyframes,
        options,
        cancelled: false,
        finished: false,
        cancel() {
          if (this.cancelled || this.finished) return;
          this.cancelled = true;
          for (const cb of listeners.get("cancel") ?? []) cb();
        },
        finish() {
          if (this.cancelled || this.finished) return;
          this.finished = true;
          for (const cb of listeners.get("finish") ?? []) cb();
        },
        addEventListener(type, cb) {
          if (!listeners.has(type)) listeners.set(type, []);
          listeners.get(type).push(cb);
        },
      };
      animRecords.push(record);
      return record;
    };

    const closeRef = createRef();
    const activityRef = createRef();
    const folderRef = createRef();
    const boxRef = createRef();
    const compassRef = createRef();

    const view = await render(
      h("div", null,
        h(PanelLeftCloseIcon, { ref: closeRef, size: 20 }),
        h(ActivityIcon, { ref: activityRef, size: 20 }),
        h(FolderOpenIcon, { ref: folderRef, size: 20 }),
        h(BoxIcon, { ref: boxRef, size: 20 }),
        h(CompassIcon, { ref: compassRef, size: 20 }),
      ),
    );
    const token = Symbol("test-rail-drag");
    try {
      // 1. At rest: zero inline stroke-dasharray or transform animations.
      assert.equal(animRecords.length, 0);
      for (const p of view.container.querySelectorAll("path")) {
        assert.equal(p.style.strokeDasharray, "", "resting path has zero inline strokeDasharray");
      }

      // 2. One-shot stroke-draw (ActivityIcon + BoxIcon): sets transient strokeDasharray
      //    only during animation and clears on finish; stopAnimation after finish is a no-op.
      activityRef.current.startAnimation();
      assert.equal(animRecords.length, 1);
      assert.equal(animRecords[0].el.style.strokeDasharray, "1 1");
      assert.equal(animRecords[0].options.duration, 600);
      animRecords[0].finish();
      assert.equal(animRecords[0].el.style.strokeDasharray, "", "strokeDasharray cleared on finish");
      activityRef.current.stopAnimation();
      assert.equal(animRecords.length, 1, "one-shot stopAnimation after finish spawns 0 animations");

      boxRef.current.startAnimation();
      assert.equal(animRecords.length, 4, "BoxIcon animates all 3 paths");
      for (const r of animRecords.slice(1, 4)) r.finish();
      for (const r of animRecords.slice(1, 4)) {
        assert.equal(r.el.style.strokeDasharray, "", "BoxIcon paths cleared on finish");
      }

      // 3. Transform-based icons (PanelLeftCloseIcon + FolderOpenIcon).
      closeRef.current.startAnimation();
      folderRef.current.startAnimation();
      assert.equal(animRecords.length, 6);
      assert.equal(animRecords[4].keyframes[1].transform, "translateX(-1.5px)");
      assert.equal(animRecords[5].keyframes[1].transform, "rotate(-8deg)");
      animRecords[4].finish();
      animRecords[5].finish();

      // 4. Two-state CompassIcon: enter spins 0->360, leave spins 360->0, idle leave is no-op.
      compassRef.current.startAnimation();
      assert.equal(animRecords.length, 7);
      assert.equal(animRecords[6].keyframes[0].transform, "rotate(0deg)");
      assert.equal(animRecords[6].keyframes.at(-1).transform, "rotate(360deg)");
      animRecords[6].finish();
      compassRef.current.stopAnimation();
      assert.equal(animRecords.length, 8);
      assert.equal(animRecords[7].keyframes[0].transform, "rotate(360deg)");
      assert.equal(animRecords[7].keyframes.at(-1).transform, "rotate(0deg)");
      animRecords[7].finish();
      compassRef.current.stopAnimation();
      assert.equal(animRecords.length, 8, "CompassIcon repeated stopAnimation at rest is a no-op");

      // 5. Mid-flight cancellation when viewportMoving() engages (rail drag / toggle starts).
      compassRef.current.startAnimation();
      activityRef.current.startAnimation();
      const compassLive = animRecords[8];
      const activityLive = animRecords[9];
      assert.equal(compassLive.cancelled, false);
      assert.equal(activityLive.el.style.strokeDasharray, "1 1");

      setRailSizing(token, true);
      assert.equal(compassLive.cancelled, true, "rail drag immediately cancels in-flight CompassIcon spin");
      assert.equal(activityLive.cancelled, true, "rail drag immediately cancels in-flight ActivityIcon draw");
      assert.equal(activityLive.el.style.strokeDasharray, "", "cancelled ActivityIcon clears strokeDasharray");

      // 6. While viewportMoving() is true, new hover enter/leave spawns 0 WAAPI animations.
      const beforeDragCalls = animRecords.length;
      compassRef.current.startAnimation();
      compassRef.current.stopAnimation();
      folderRef.current.startAnimation();
      boxRef.current.startAnimation();
      assert.equal(animRecords.length, beforeDragCalls, "zero icon animations start during viewport motion");
    } finally {
      setRailSizing(token, false);
      window.Element.prototype.animate = origAnimate;
      await view.unmount();
    }
  });
});

// ---------------------------------------------------------------------------
// 3. Off-Screen .msg-slot Layout Containment
// ---------------------------------------------------------------------------
describe("Wave 2-C #3: Off-screen .msg-slot containment covers main #messages-mount and peer panes", () => {
  test("transcript.css targets #messages-mount > .msg-slot and div[style*=contents] > .msg-slot for content-visibility:auto and passes postcss-has-ancestor", async () => {
    const css = readWeb("app/styles/chat/pane/transcript.css");

    // Intrinsic block-size fallback applies to direct, #messages-mount, and display:contents .msg-slot mounts.
    assert.match(
      css,
      /\.chat-messages > \.msg-slot,\s*\.chat-messages > #messages-mount > \.msg-slot,\s*\.chat-messages > div\[style\*="contents"\] > \.msg-slot[\s\S]*?contain-intrinsic-inline-size:\s*auto none;\s*contain-intrinsic-block-size:\s*auto 120px;/,
    );

    // Mid-resize/toggle data-width-settling applies content-visibility:auto + 50vw clip margin to #messages-mount > .msg-slot.
    assert.match(
      css,
      /\.chat-area\[data-width-settling\] \.chat-messages > \.msg-slot,\s*\.chat-area\[data-width-settling\] \.chat-messages > #messages-mount > \.msg-slot,\s*\.chat-area\[data-width-settling\] \.chat-messages > div\[style\*="contents"\] > \.msg-slot[\s\S]*?content-visibility:\s*auto;\s*overflow-clip-margin:\s*50vw;/,
    );

    // Held off-screen slots apply permanent content-visibility:auto alongside contain:layout style paint.
    assert.match(
      css,
      /\.msg-slot\[data-held\]\s*\{[^}]*contain:\s*layout style paint;[^}]*content-visibility:\s*auto;/s,
    );

    await assert.doesNotReject(
      () => postcss([hasAncestorPlugin()]).process(css, { from: "app/styles/chat/pane/transcript.css" }),
      "transcript.css must pass postcss-has-ancestor.cjs",
    );
  });

  test("message-rows.tsx emits cached containIntrinsicBlockSize on live .msg-slot while keeping exact height on [data-held]", () => {
    const rowsTsx = readWeb("components/chat/messages/list/rows/message-rows.tsx");
    assert.match(rowsTsx, /style\.containIntrinsicBlockSize = `auto \$\{cachedHeight\}px`/);
    assert.match(rowsTsx, /const heldHeight = live \? null : getRowHeight\(chatKey, id\) \?\? ROW_ESTIMATE_PX;/);
    assert.match(rowsTsx, /const liveCachedHeight = live \? getRowHeight\(chatKey, id\) : undefined;/);
    assert.match(rowsTsx, /style=\{heldHeight != null \? \{ height: heldHeight \} : liveSlotStyle\(played, liveCachedHeight\)\}/);
  });
});

// ---------------------------------------------------------------------------
// 4. O(1) keybindings/registry.ts Dispatch & Zero-Reflow DOM Layer Guards
// ---------------------------------------------------------------------------
describe("Wave 2-C #4: O(1) keybindings registry dispatch and zero-reflow layer checks", () => {
  const press = (key, init = {}) => {
    let prevented = false;
    return {
      key,
      code: init.code ?? "",
      metaKey: false,
      ctrlKey: false,
      altKey: false,
      shiftKey: false,
      isComposing: false,
      ...init,
      get defaultPrevented() { return prevented; },
      preventDefault() { prevented = true; },
    };
  };

  test("indexed dispatch preserves table order, shifted punctuation, Option dead keys, chords, and O(1) typing fast-path", async () => {
    const registry = await import("../../lib/keybindings/registry.ts");
    registry.configureKeybindings({ platform: "mac", surfaces: ["web"] });

    const hits = [];
    const offFind = registry.registerShortcut("chat.find", () => { hits.push("find"); });
    const offPalette = registry.registerShortcut("app.commandPalette", () => { hits.push("palette"); }, { capture: true });
    try {
      // Shifted punctuation ("?" on Shift+Slash)
      registry.setBindings({ "chat.find": "?", "app.commandPalette": "mod+alt+u" });
      const q = press("?", { code: "Slash", shiftKey: true });
      assert.equal(registry.dispatchKeydown(q), true);
      assert.deepEqual(hits, ["find"]);
      assert.equal(q.defaultPrevented, true);

      // macOS Option dead key (Option+Cmd+U types "¨", physical code KeyU)
      const optU = press("¨", { code: "KeyU", metaKey: true, altKey: true });
      assert.equal(registry.dispatchKeydownCapture(optU), true);
      assert.deepEqual(hits, ["find", "palette"]);

      // Chord completion blocks single-stroke fallback on the second key
      hits.length = 0;
      registry.setBindings({ "chat.find": "mod+k mod+f", "app.newChat": "mod+f" });
      let newChatFired = 0;
      const offNew = registry.registerShortcut("app.newChat", () => { newChatFired += 1; });
      try {
        assert.equal(registry.dispatchKeydown(press("k", { code: "KeyK", metaKey: true })), true);
        assert.equal(registry.dispatchKeydown(press("f", { code: "KeyF", metaKey: true })), true);
        assert.deepEqual(hits, ["find"]);
        assert.equal(newChatFired, 0, "chord completion must not fall through to single-stroke mod+f");
      } finally {
        offNew();
      }

      // Reset to default bindings (no chords) and benchmark 5,000 normal typing keystrokes
      registry.setBindings({});
      const started = performance.now();
      for (let i = 0; i < 5000; i++) {
        const ch = String.fromCharCode(97 + (i % 26));
        const ev = press(ch, { code: `Key${ch.toUpperCase()}` });
        assert.equal(registry.dispatchKeydownCapture(ev), false);
        assert.equal(registry.dispatchKeydown(ev), false);
      }
      const elapsedMs = performance.now() - started;
      assert.ok(elapsedMs < 250, `5,000 O(1) keydown dispatches took ${elapsedMs.toFixed(1)}ms (expected < 250ms)`);
    } finally {
      offFind();
      offPalette();
      registry.setBindings({});
    }
  });

  test("tabIsFree skips getClientRects() inside [data-hidden], [data-file-pane-hidden], content-visibility:hidden, and inactive .right-view", async () => {
    const { tabIsFree } = await import("../../lib/keybindings/tab-key.ts");
    const dom = new JSDOM(`<body>
      <div data-hidden><div role="menu"></div></div>
      <div data-file-pane-hidden><div role="listbox"></div></div>
      <div role="dialog" style="content-visibility: hidden"></div>
      <aside class="right-sidebar" data-view="files">
        <div class="right-view" data-view="overview"><div role="listbox"></div></div>
        <div class="right-view" data-view="running"><div role="menu"></div></div>
      </aside>
    </body>`);
    const doc = dom.window.document;
    let rectReads = 0;
    for (const el of doc.querySelectorAll("[role='dialog'], [role='menu'], [role='listbox']")) {
      el.getClientRects = () => { rectReads += 1; return [{}]; };
    }
    assert.equal(tabIsFree(doc), true);
    assert.equal(rectReads, 0, "hidden/inactive right-view layers must perform 0 getClientRects() forced layouts");

    // Switching right-sidebar to "overview" makes the overview listbox active, blocking Tab.
    doc.querySelector(".right-sidebar").setAttribute("data-view", "overview");
    assert.equal(tabIsFree(doc), false);
    assert.equal(rectReads, 1);
  });

  test("toolsExpandKeyFree checks hidden/closed attributes BEFORE getClientRects() (0 forced layouts on closed dialogs)", async () => {
    const { toolsExpandKeyFree } = await import("../../components/chat/composer/chat-shortcuts.tsx");
    const dom = new JSDOM(`<body>
      <div role="dialog" hidden></div>
      <div role="dialog" data-state="closed"></div>
      <div aria-hidden="true"><div role="alertdialog"></div></div>
      <div data-rail-hidden><div role="dialog"></div></div>
      <div data-hidden><div role="dialog"></div></div>
      <div role="dialog" style="display: none"></div>
      <div role="dialog" style="content-visibility: hidden"></div>
    </body>`);
    const doc = dom.window.document;
    let rectReads = 0;
    for (const el of doc.querySelectorAll("[role='dialog'], [role='alertdialog']")) {
      el.getClientRects = () => { rectReads += 1; return [{}]; };
    }
    assert.equal(toolsExpandKeyFree(doc), true);
    assert.equal(rectReads, 0, "closed/hidden dialogs must never trigger getClientRects() on Ctrl+O");

    // A genuinely visible dialog blocks toolsExpandKeyFree.
    const openDialog = doc.createElement("div");
    openDialog.setAttribute("role", "dialog");
    openDialog.getClientRects = () => { rectReads += 1; return [{}]; };
    doc.body.appendChild(openDialog);
    assert.equal(toolsExpandKeyFree(doc), false);
    assert.equal(rectReads, 1);
  });
});
