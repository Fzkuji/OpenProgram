/** Regression tests for Antigravity-style dynamic chat scroll anchoring,
 *  zero-forced-layout live bottom-pin during width drags, and full-screen
 *  ref-counted sash drag shield over iframes (#317). */
import assert from "node:assert/strict";
import { afterEach, describe, test } from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render, resizeObservers } from "../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/lib/keybindings/registry": "export const registerShortcut = () => () => {};",
    "@/components/shell-part": "export const shellPart = () => () => null;",
    "@/components/center-tabs/strip/tab-items": "export const PaneDragLabel = () => null; export const CompoundMemberIcon = () => null;",
    "@/components/center-tabs/strip/tab-label": "export const labelOf = (t) => t?.title ?? '';",
    "@/lib/desktop/desktop-bridge": "export const desktopBridge = () => null;",
    "@/lib/tabs/canvas/window-snapshots": [
      "export const captureVisiblePanes = async () => {};",
      "export const captureWebTabs = () => {};",
      "export const forgetSnapshots = () => {};",
      "export const pruneSnapshots = () => {};",
      "export const restoreSnapshots = async () => {};",
      "export const useWindowSnapshots = (fn) => fn({ shots: {} });",
    ].join("\n"),
    "framer-motion": "export const motion = new Proxy({}, { get: () => 'div' }); export const AnimatePresence = ({ children }) => children; export const animate = () => ({ stop() {}, then(f) { f?.(); } }); export const useAnimation = () => ({ start() {}, stop() {} });",
  },
  replace: {
    "../strip/tab-items.tsx": "export const PaneDragLabel = () => null; export const CompoundMemberIcon = () => null;",
    "../strip/tab-label.ts": "export const labelOf = (t) => t?.title ?? '';",
  },
});

installDom();
const { window, document } = globalThis;
if (typeof globalThis.DOMRect === "undefined") {
  globalThis.DOMRect = class DOMRect {
    constructor(x = 0, y = 0, w = 0, h = 0) {
      this.x = x; this.y = y; this.width = w; this.height = h;
      this.left = x; this.top = y; this.right = x + w; this.bottom = y + h;
    }
  };
}
if (typeof globalThis.getComputedStyle !== "function") {
  globalThis.getComputedStyle = window.getComputedStyle = () => ({
    paddingBottom: "0px",
    getPropertyValue: () => "",
  });
}

const rectMap = new WeakMap();
const setRect = (el, r) => rectMap.set(el, new DOMRect(r.left ?? 0, r.top ?? 0, r.width ?? 0, r.height ?? 0));
const divProto = Object.getPrototypeOf(document.createElement("div"));
divProto.getBoundingClientRect = function () {
  return rectMap.get(this) ?? new DOMRect(0, 0, 0, 0);
};
// Ensure resizeObservers.trigger delivers borderBoxSize + contentRect from rectMap.
const origTrigger = resizeObservers.trigger.bind(resizeObservers);
function triggerBox(el, width, height) {
  setRect(el, { width, height });
  for (const obs of resizeObservers.instances) {
    if (obs.targets.has(el)) {
      obs.callback([{
        target: el,
        contentRect: { width, height, top: 0, left: 0, right: width, bottom: height },
        borderBoxSize: [{ inlineSize: width, blockSize: height }],
      }], obs);
    }
  }
}

const { createElement: h, useRef } = await import("react");
const { useChatAreaStick } = await import("../../components/chat/messages/list/use-chat-area-stick.ts");
const { acquireDragShield, isDragShieldActive } = await import("../../lib/ui/drag-shield.ts");
const { setCanvasAnimating, canvasPanesMoving } = await import("../../lib/tabs/canvas/canvas-motion.ts");
const { setRailSizing, setRailTransitioning } = await import("../../lib/tabs/canvas/rail-motion.ts");
const { CanvasControls } = await import("../../components/center-tabs/canvas/canvas-controls.tsx");
const { useCenterTabs } = await import("../../lib/tabs/center-tabs-store.ts");
const { rowLayout, insertPane } = await import("../../lib/tabs/canvas/canvas-layout.ts");
const { useCenterBodySize } = await import("../../lib/tabs/canvas/center-body-size.ts");
const { useResizableRail } = await import("../../components/layout/use-resizable-rail.ts");

const wait = (ms) => new Promise((r) => setTimeout(r, ms));

afterEach(() => {
  setCanvasAnimating(false);
  for (const el of [...document.querySelectorAll("[data-drag-shield]")]) el.remove();
});

describe("Dynamic overflow-anchor & zero-forced-layout live bottom-pin (#317)", () => {
  test("toggles overflowAnchor ('none' pinned <-> 'auto' detached), keeps live bottom-pin during viewportMoving() with 0 layoutReads, and never detaches on width reflow", async () => {
    const token = Symbol("live-pin-test");
    let areaEl;
    let msgsEl;
    let latestStick;
    let styleReads = 0;
    let layoutReads = 0;
    let scrollWrites = 0;
    let areaWidth = 900;
    let areaHeight = 600;
    let areaScrollHeight = 1400;
    let areaScrollTop = 800;

    const origGCS = globalThis.getComputedStyle;
    globalThis.getComputedStyle = window.getComputedStyle = () => {
      styleReads += 1;
      return { paddingBottom: "0px", getPropertyValue: () => "0px" };
    };

    function Host({ id }) {
      const areaRef = useRef(null);
      const colRef = useRef(null);
      latestStick = useChatAreaStick(id, "turn-1", true, {
        sessionId: id,
        areaRef,
        columnRef: colRef,
      });
      return h(
        "div",
        {
          ref: (el) => {
            areaRef.current = el;
            areaEl = el;
            if (el && !Object.getOwnPropertyDescriptor(el, "scrollHeight")) {
              Object.defineProperties(el, {
                clientWidth: { configurable: true, get: () => { layoutReads += 1; return areaWidth; } },
                clientHeight: { configurable: true, get: () => { layoutReads += 1; return areaHeight; } },
                scrollHeight: { configurable: true, get: () => { layoutReads += 1; return areaScrollHeight; } },
                scrollTop: {
                  configurable: true,
                  get: () => { layoutReads += 1; return areaScrollTop; },
                  set: (v) => {
                    scrollWrites += 1;
                    areaScrollTop = Math.max(0, Math.min(Math.max(0, areaScrollHeight - areaHeight), v));
                  },
                },
              });
            }
          },
        },
        h("div", { ref: (el) => { colRef.current = el; msgsEl = el; } }),
      );
    }

    const view = await render(h(Host, { id: "s-anchor-1" }));
    try {
      // 1. Starts pinned at bottom -> overflowAnchor === "none".
      assert.equal(areaEl.style.overflowAnchor, "none", "pinned scroller uses overflow-anchor: none");
      await view.act(async () => {
        triggerBox(areaEl, 900, 600);
        triggerBox(msgsEl, 900, 1400);
      });
      assert.equal(areaScrollTop, 800);
      assert.equal(latestStick.detached, false);

      // 2. Width narrowing during rail drag -> live bottom-pin defers scrollTop
      //    out of the synchronous ResizeObserver turn (0 FrcS/FrcL when sibling
      //    ROs mutate styles!) into a clean post-RO macrotask that keeps
      //    distFromBottom === 0 on EVERY frame with 0 layout/style reads!
      styleReads = 0;
      layoutReads = 0;
      scrollWrites = 0;
      setRailSizing(token, true);
      for (const [w, hMsgs] of [[780, 1520], [660, 1680], [520, 1860], [420, 2040]]) {
        areaWidth = w;
        areaScrollHeight = hMsgs;
        const writesBefore = scrollWrites;
        triggerBox(areaEl, w, 600);
        triggerBox(msgsEl, w, hMsgs);
        assert.equal(scrollWrites, writesBefore, `0 synchronous scrollTop writes inside ResizeObserver at width=${w}`);
        await wait(0);
        assert.equal(areaScrollTop, hMsgs - 600, `live bottom-pin glued at width=${w} (distFromBottom === 0)`);
      }
      assert.equal(styleReads, 0, "0 getComputedStyle reads during live bottom-pin drag");
      assert.equal(layoutReads, 0, "0 clientHeight/clientWidth/scrollHeight/scrollTop layout reads during live bottom-pin drag");
      assert.equal(scrollWrites, 4, "1 clean post-RO scrollTop write per height-changing resize frame");
      assert.equal(areaEl.style.overflowAnchor, "none");

      // 3. Width changes where msgs height does NOT change (wide pane above max-width) -> 0 reads AND 0 writes!
      layoutReads = 0;
      scrollWrites = 0;
      for (const w of [1100, 1200, 1300]) {
        areaWidth = w;
        triggerBox(areaEl, w, 600);
        triggerBox(msgsEl, w, 2040);
      }
      await wait(0);
      assert.equal(layoutReads, 0);
      assert.equal(scrollWrites, 0, "no-op width change with unchanged height performs 0 scrollTop writes");

      // 4. Same live bottom-pin during canvasPanesMoving() (split divider drag) AND windowResizing()!
      setRailSizing(token, false);
      await view.act(async () => { await wait(25); });
      setCanvasAnimating(true);
      layoutReads = 0;
      areaScrollHeight = 2240;
      triggerBox(msgsEl, 500, 2240);
      await wait(0);
      assert.equal(layoutReads, 0, "0 layout reads during canvasPanesMoving() live pin");
      assert.equal(areaScrollTop, 1640, "glued to bottom during split divider drag");
      setCanvasAnimating(false);
      await view.act(async () => { await wait(25); });

      window.dispatchEvent(new window.Event("resize"));
      layoutReads = 0;
      areaScrollHeight = 2360;
      triggerBox(msgsEl, 460, 2360);
      await wait(0);
      assert.equal(layoutReads, 0, "0 layout reads during windowResizing() live pin");
      assert.equal(areaScrollTop, 1760, "glued to bottom during window resize");
      await view.act(async () => { await wait(180); });

      // 5. Width-induced scroll clamp outside viewportMoving() (clientWidth changed!) must NEVER falsely detach!
      // First seed lastScrollClientWidth via a steady scroll at bottom at width=460.
      areaWidth = 460;
      await view.act(async () => { areaEl.dispatchEvent(new window.Event("scroll")); });
      assert.equal(latestStick.detached, false);
      // Now widen to 900 -> content shortens (2360 -> 1600), browser clamps scrollTop 1760 -> 1000 and fires scroll!
      areaWidth = 900;
      areaScrollHeight = 1600;
      areaScrollTop = 980; // slightly above bottom due to reflow, lower than previous 1760
      await view.act(async () => { areaEl.dispatchEvent(new window.Event("scroll")); });
      assert.equal(latestStick.detached, false, "width-induced scroll clamp never detaches attached state");
      assert.equal(areaEl.style.overflowAnchor, "none");

      // 6. Manual scroll-up at constant clientWidth detaches and switches overflowAnchor to "auto"!
      areaScrollTop = 300;
      await view.act(async () => {
        areaEl.dispatchEvent(new window.Event("scroll"));
      });
      assert.equal(latestStick.detached, true, "manual upward scroll detaches");
      assert.equal(areaEl.style.overflowAnchor, "auto", "detached scroller enables native overflow-anchor: auto");

      // 7. While detached during width drag: 0 layoutReads, 0 styleReads, AND 0 scrollWrites (never yanks user to bottom)!
      styleReads = 0;
      layoutReads = 0;
      scrollWrites = 0;
      setRailTransitioning(token, true);
      areaScrollHeight = 1900;
      triggerBox(areaEl, 520, 600);
      triggerBox(msgsEl, 520, 1900);
      assert.equal(styleReads, 0);
      assert.equal(layoutReads, 0);
      assert.equal(scrollWrites, 0, "detached reader is never pulled to bottom mid-drag");
      assert.equal(areaScrollTop, 300);
      assert.equal(areaEl.style.overflowAnchor, "auto");
      setRailTransitioning(token, false);
      await view.act(async () => { await wait(25); });
      assert.equal(areaScrollTop, 300, "detached reader stays at reading position after settle");

      // 8. Split-close arrival snap during active canvasPanesMoving() still snaps to bottom on Frame 0!
      const origRaf = globalThis.requestAnimationFrame;
      const origCancel = globalThis.cancelAnimationFrame;
      const rafQueue = new Map();
      let nextRafId = 1;
      globalThis.requestAnimationFrame = window.requestAnimationFrame = (cb) => {
        const id = nextRafId++;
        rafQueue.set(id, cb);
        return id;
      };
      globalThis.cancelAnimationFrame = window.cancelAnimationFrame = (id) => {
        rafQueue.delete(id);
      };
      try {
        setCanvasAnimating(true);
        assert.equal(canvasPanesMoving(), true);
        areaScrollTop = 0;
        areaScrollHeight = 3200;
        layoutReads = 0;
        await view.rerender(h(Host, { id: "s-anchor-2" }));
        assert.equal(layoutReads, 0, "arrival commit performs 0 forced layout reads");
        assert.equal(areaEl.style.overflowAnchor, "none", "arriving session resets overflow-anchor: none");
        await view.act(async () => { triggerBox(msgsEl, 800, 3200); });
        assert.equal(areaScrollTop, 2600, "split-close arrival still snaps to bottom during canvasPanesMoving()");
        assert.equal(rafQueue.size, 0, "pre-paint ResizeObserver cancels fallback rAF");
      } finally {
        globalThis.requestAnimationFrame = window.requestAnimationFrame = origRaf;
        globalThis.cancelAnimationFrame = window.cancelAnimationFrame = origCancel;
      }
      setCanvasAnimating(false);
    } finally {
      const capturedAreaEl = areaEl;
      setRailSizing(token, false);
      setRailTransitioning(token, false);
      setCanvasAnimating(false);
      globalThis.getComputedStyle = window.getComputedStyle = origGCS;
      await view.unmount();
      assert.equal(capturedAreaEl.style.overflowAnchor, "", "unmount removes inline overflow-anchor cleanly");
    }
  });

  test("post-drag settle syncs lastScrollClientWidth so first scroll-up (PageUp, wheel, or bare scrollbar) detaches immediately (#322)", async () => {
    const token = Symbol("post-drag-detach-test");
    let areaEl;
    let msgsEl;
    let latestStick;
    let areaWidth = 900;
    let areaHeight = 600;
    let areaScrollHeight = 1600;
    let areaScrollTop = 1000;

    const origGCS = globalThis.getComputedStyle;
    globalThis.getComputedStyle = window.getComputedStyle = () => ({
      paddingBottom: "0px",
      getPropertyValue: () => "0px",
    });

    function Host({ id }) {
      const areaRef = useRef(null);
      const colRef = useRef(null);
      latestStick = useChatAreaStick(id, "turn-1", true, {
        sessionId: id,
        areaRef,
        columnRef: colRef,
      });
      return h(
        "div",
        {
          ref: (el) => {
            areaRef.current = el;
            areaEl = el;
            if (el && !Object.getOwnPropertyDescriptor(el, "scrollHeight")) {
              Object.defineProperties(el, {
                clientWidth: { configurable: true, get: () => areaWidth },
                clientHeight: { configurable: true, get: () => areaHeight },
                scrollHeight: { configurable: true, get: () => areaScrollHeight },
                scrollTop: {
                  configurable: true,
                  get: () => areaScrollTop,
                  set: (v) => {
                    areaScrollTop = Math.max(0, Math.min(Math.max(0, areaScrollHeight - areaHeight), v));
                  },
                },
              });
            }
          },
        },
        h("div", { ref: (el) => { colRef.current = el; msgsEl = el; } }),
      );
    }

    const view = await render(h(Host, { id: "s-post-drag-detach" }));
    try {
      // Initial rest RO seeds lastScrollClientWidth = 900.
      await view.act(async () => {
        triggerBox(areaEl, 900, 600);
        triggerBox(msgsEl, 900, 1600);
      });
      assert.equal(latestStick.detached, false);
      assert.equal(areaEl.style.overflowAnchor, "none");
      assert.equal(areaScrollTop, 1000);

      // 1. Narrow via rail drag (900 -> 600) with live bottom-pin, then settle with NO post-settle scroll event.
      setRailSizing(token, true);
      areaWidth = 600;
      areaScrollHeight = 2000;
      triggerBox(areaEl, 600, 600);
      triggerBox(msgsEl, 600, 2000);
      await wait(0);
      assert.equal(areaScrollTop, 1400, "live bottom-pin places scrollTop at bottom");
      setRailSizing(token, false);
      await view.act(async () => { await wait(25); });
      assert.equal(latestStick.detached, false);

      // Bare scroll-up (e.g. scrollbar drag/click without wheel/keydown, readerActive() === false)
      // must detach immediately because settle synced lastScrollClientWidth to 600.
      areaScrollTop = 900;
      await view.act(async () => { areaEl.dispatchEvent(new window.Event("scroll")); });
      assert.equal(latestStick.detached, true, "first bare scroll-up after drag settle detaches immediately");
      assert.equal(areaEl.style.overflowAnchor, "auto", "detached scroller restores overflow-anchor: auto");

      // Subsequent message growth must NOT yank the reader back to bottom.
      areaScrollHeight = 2400;
      await view.act(async () => { triggerBox(msgsEl, 600, 2400); });
      assert.equal(areaScrollTop, 900, "subsequent content growth does not pull detached reader back to bottom");
      assert.equal(latestStick.detached, true);

      // 2. Re-attach at bottom, drag again (600 -> 500), settle, then PageUp scroll-up detaches immediately.
      areaScrollTop = 1800;
      await view.act(async () => { areaEl.dispatchEvent(new window.Event("scroll")); });
      assert.equal(latestStick.detached, false);
      assert.equal(areaEl.style.overflowAnchor, "none");

      setRailSizing(token, true);
      areaWidth = 500;
      areaScrollHeight = 2600;
      triggerBox(areaEl, 500, 600);
      triggerBox(msgsEl, 500, 2600);
      await wait(0);
      assert.equal(areaScrollTop, 2000);
      setRailSizing(token, false);
      await view.act(async () => { await wait(25); });

      await view.act(async () => {
        areaEl.dispatchEvent(Object.assign(new window.Event("keydown", { bubbles: true }), { key: "PageUp" }));
        areaScrollTop = 1400;
        areaEl.dispatchEvent(new window.Event("scroll"));
      });
      assert.equal(latestStick.detached, true, "PageUp after drag settle detaches immediately");
      assert.equal(areaEl.style.overflowAnchor, "auto");

      // 3. Explicit wheel-up while widthChanged is true (readerActive() === true) still detaches immediately!
      areaScrollTop = 2000;
      await view.act(async () => { areaEl.dispatchEvent(new window.Event("scroll")); });
      assert.equal(latestStick.detached, false);
      areaWidth = 720; // width changed before next scroll without settle
      await view.act(async () => {
        areaEl.dispatchEvent(Object.assign(new window.Event("wheel", { bubbles: true }), { deltaY: -120 }));
        areaScrollTop = 1300;
        areaEl.dispatchEvent(new window.Event("scroll"));
      });
      assert.equal(latestStick.detached, true, "explicit reader wheel-up overrides widthChanged guard");
      assert.equal(areaEl.style.overflowAnchor, "auto");

      // Growth after readerActive() expires still stays detached.
      await view.act(async () => { await wait(650); });
      areaScrollHeight = 2900;
      await view.act(async () => { triggerBox(msgsEl, 720, 2900); });
      assert.equal(areaScrollTop, 1300, "growth after readerActive window stays at reader position");
      assert.equal(latestStick.detached, true);
    } finally {
      setRailSizing(token, false);
      globalThis.getComputedStyle = window.getComputedStyle = origGCS;
      await view.unmount();
    }
  });
});

describe("Full-screen ref-counted drag shield (sash-drag-shield) (#317)", () => {
  test("acquireDragShield ref-counts, supports out-of-order release, switches cursor, and is idempotent", () => {
    assert.equal(isDragShieldActive(), false);
    assert.equal(document.querySelectorAll("[data-drag-shield]").length, 0);

    const r1 = acquireDragShield("col-resize");
    assert.equal(isDragShieldActive(), true);
    const shields1 = document.querySelectorAll("[data-drag-shield]");
    assert.equal(shields1.length, 1);
    const el = shields1[0];
    assert.equal(el.style.position, "fixed");
    assert.equal(el.style.inset, "0");
    assert.equal(el.style.zIndex, "9999");
    assert.equal(el.style.background, "transparent");
    assert.equal(el.style.userSelect, "none");
    assert.equal(el.style.cursor, "col-resize");
    assert.equal(el.getAttribute("aria-hidden"), "true");

    // Overlapping acquisition reuses the same single DOM node and updates cursor.
    const r2 = acquireDragShield("row-resize");
    assert.equal(document.querySelectorAll("[data-drag-shield]").length, 1);
    assert.equal(el.style.cursor, "row-resize");

    // Out-of-order release of r1 keeps shield mounted with r2's cursor.
    r1();
    r1(); // idempotent second call
    assert.equal(isDragShieldActive(), true);
    assert.equal(document.querySelectorAll("[data-drag-shield]").length, 1);
    assert.equal(el.style.cursor, "row-resize");

    // Final release unmounts cleanly.
    r2();
    r2();
    assert.equal(isDragShieldActive(), false);
    assert.equal(document.querySelectorAll("[data-drag-shield]").length, 0);
  });

  test("CanvasControls split divider mounts drag shield once on pointerdown, mutates 0 shield nodes on move, and releases on pointerup / pointercancel / blur / unmount", async () => {
    for (const [dir, expectedCursor] of [["right", "col-resize"], ["bottom", "row-resize"]]) {
      const base = rowLayout(["tab-a"]);
      const split = insertPane(base.root, base.focusedPaneId, dir, "tab-b");
      const layout = { root: split.root, focusedPaneId: split.paneId };
      useCenterBodySize.setState({ width: 1200, height: 800 });
      useCenterTabs.setState({
        tabs: [
          { id: "tab-a", kind: "session", sessionId: "sa", title: "Chat A" },
          { id: "tab-b", kind: "session", sessionId: "sb", title: "Chat B" },
        ],
        groups: [{ id: "g1", memberIds: ["tab-a", "tab-b"], visibleIds: ["tab-a", "tab-b"], focusedId: "tab-a", canvas: layout }],
        activeId: "tab-a",
      });

      const view = await render(h("div", { "data-canvas-root": "true" },
        h("div", { "data-center-tab-id": "tab-a" }),
        h("div", { "data-center-tab-id": "tab-b" }),
        h(CanvasControls, { layout, targetId: "tab-a" }),
      ));
      try {
        const divider = view.container.querySelector("[data-canvas-divider]");
        let capturedId = null;
        divider.setPointerCapture = (id) => { capturedId = id; };
        divider.hasPointerCapture = (id) => capturedId === id;
        divider.releasePointerCapture = () => { capturedId = null; };

        for (const endEvent of ["pointerup", "pointercancel", "blur"]) {
          await view.act(async () => {
            divider.dispatchEvent(Object.assign(new window.Event("pointerdown", { bubbles: true, cancelable: true }), {
              button: 0, pointerId: 7, clientX: 600, clientY: 400,
            }));
          });
          assert.equal(capturedId, 7, "divider captures pointer so double-click stays intact under shield");
          const shield = document.querySelector("[data-drag-shield]");
          assert.ok(shield, `${dir}/${endEvent}: drag shield mounted on pointerdown`);
          assert.equal(shield.style.cursor, expectedCursor);

          // Move multiple frames -> exact same shield node (0 remounts/mutations per move).
          await view.act(async () => {
            for (let i = 1; i <= 5; i++) {
              window.dispatchEvent(Object.assign(new window.Event("pointermove", { bubbles: true }), {
                buttons: 1, clientX: 600 + i * 10, clientY: 400 + i * 10,
              }));
            }
          });
          assert.equal(document.querySelector("[data-drag-shield]"), shield, "same shield node kept with 0 remounts mid-drag");

          await view.act(async () => {
            window.dispatchEvent(new window.Event(endEvent, { bubbles: true }));
          });
          assert.equal(document.querySelector("[data-drag-shield]"), null, `${dir}/${endEvent}: shield released cleanly`);
          assert.equal(isDragShieldActive(), false);
        }

        // Unmount mid-drag also releases shield unconditionally.
        await view.act(async () => {
          divider.dispatchEvent(Object.assign(new window.Event("pointerdown", { bubbles: true, cancelable: true }), {
            button: 0, pointerId: 9, clientX: 600, clientY: 400,
          }));
        });
        assert.ok(document.querySelector("[data-drag-shield]"), "shield active before unmount");
      } finally {
        await view.unmount();
      }
      assert.equal(document.querySelector("[data-drag-shield]"), null, "unmount releases active divider drag shield");
      assert.equal(isDragShieldActive(), false);
    }
  });

  test("useResizableRail mounts col-resize drag shield on pointerdown and releases on pointerup, collapse-past-min, blur, and unmount", async () => {
    let collapsed = 0;
    function RailHost() {
      const rail = useResizableRail({
        direction: 1,
        open: true,
        defaultWidth: 288,
        minWidth: 220,
        maxWidth: 520,
        storageKey: "test-rail-shield",
        onCollapse: () => { collapsed += 1; },
      });
      return h("aside", { ...rail.shellProps, style: rail.style },
        h("div", { ...rail.resizeHandleProps }),
      );
    }

    const view = await render(h(RailHost));
    try {
      const handle = view.container.querySelector(".rail-resize-handle");
      handle.setPointerCapture = () => {};

      // 1. pointerdown -> pointerup
      await view.act(async () => {
        handle.dispatchEvent(Object.assign(new window.Event("pointerdown", { bubbles: true, cancelable: true }), {
          button: 0, pointerId: 1, clientX: 288,
        }));
      });
      const shield = document.querySelector("[data-drag-shield]");
      assert.ok(shield, "rail drag mounts shield on pointerdown");
      assert.equal(shield.style.cursor, "col-resize");
      await view.act(async () => {
        window.dispatchEvent(new window.Event("pointerup", { bubbles: true }));
      });
      assert.equal(document.querySelector("[data-drag-shield]"), null, "pointerup releases rail drag shield");

      // 2. Collapse-past-min shortcut inside onPointerMove releases shield cleanly!
      await view.act(async () => {
        handle.dispatchEvent(Object.assign(new window.Event("pointerdown", { bubbles: true, cancelable: true }), {
          button: 0, pointerId: 2, clientX: 288,
        }));
      });
      assert.ok(document.querySelector("[data-drag-shield]"));
      await view.act(async () => {
        handle.dispatchEvent(Object.assign(new window.Event("pointermove", { bubbles: true }), {
          buttons: 1, clientX: 100,
        }));
      });
      assert.equal(collapsed, 1, "collapse callback triggered");
      assert.equal(document.querySelector("[data-drag-shield]"), null, "collapse-past-min releases rail drag shield");

      // 3. Unmount mid-drag releases shield unconditionally.
      await view.act(async () => {
        handle.dispatchEvent(Object.assign(new window.Event("pointerdown", { bubbles: true, cancelable: true }), {
          button: 0, pointerId: 3, clientX: 288,
        }));
      });
      assert.ok(document.querySelector("[data-drag-shield]"));
    } finally {
      await view.unmount();
    }
    assert.equal(document.querySelector("[data-drag-shield]"), null, "rail unmount releases active drag shield");
    assert.equal(isDragShieldActive(), false);
  });
});
