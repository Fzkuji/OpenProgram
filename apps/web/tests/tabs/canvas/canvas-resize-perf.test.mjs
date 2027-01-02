// Wave 4 Track C-A regression suite:
// 1. Zero-React-Render split divider drag (DOM-direct calc() geometry) + deferred post-paint release
// 2. Zero wasted full-chat ghostOf() clones in captureCanvasTransition()
// 3. Clean fullscreen Frame-0 (setCanvasAnimating(true) before attribute) + batched exit settle
// 4. CanvasOverview closed-state zero subscriptions + rAF-coalesced motion-gated ResizeObserver
// 5. PeerSessionPane borderBoxSize + motion gating & FileCardPreviews motion-coalesced useWidth
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { afterEach, describe, test } from "node:test";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

import { installLoader, STUBS, webRoot } from "../../_support/load.mjs";
import { installDom, render, resizeObservers } from "../../_support/dom.mjs";

const rootDir = fileURLToPath(webRoot);
const readSource = (rel) => readFileSync(join(rootDir, rel), "utf8");

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/lib/keybindings/registry": "export const registerShortcut = () => () => {};",
    "@/components/shell-part": "export const shellPart = () => () => null;",
    "@/components/center-tabs/strip/tab-items": "export const PaneDragLabel = () => null; export const CompoundMemberIcon = () => null;",
    "@/components/center-tabs/strip/tab-label": "export const labelOf = (t) => t?.title ?? '';",
    "@/components/files/file-type-icon": "export const FileTypeIcon = () => null;",
    "@/lib/desktop/desktop-bridge": "export const desktopBridge = () => null; export const buildTransferPayload = () => null;",
    "@/lib/tabs/canvas/window-snapshots": [
      "export const captureVisiblePanes = async () => {};",
      "export const captureWebTabs = () => {};",
      "export const forgetSnapshots = () => {};",
      "export const pruneSnapshots = () => {};",
      "export const restoreSnapshots = async () => {};",
      "export const useWindowSnapshots = (fn) => fn({ shots: {} });",
    ].join("\n"),
    "framer-motion": [
      "import { createElement as h } from 'react';",
      "export const animate = () => ({ stop() {} });",
      "export const motion = { div: (p) => h('div', p), span: (p) => h('span', p), button: (p) => h('button', p) };",
    ].join("\n"),
  },
  replace: {
    "/components/center-tabs/strip/tab-items.tsx": "export const PaneDragLabel = () => null; export const CompoundMemberIcon = () => null; export const labelOf = (t) => t?.title ?? '';",
    "/components/center-tabs/strip/tab-label.ts": "export const labelOf = (t) => t?.title ?? '';",
  },
});

installDom();
globalThis.getComputedStyle ??= (el) => ({ display: el.style?.display === "none" ? "none" : "block" });
globalThis.DOMRect ??= class DOMRect {
  constructor(x = 0, y = 0, width = 0, height = 0) {
    Object.assign(this, { x, y, width, height, left: x, top: y, right: x + width, bottom: y + height });
  }
};

const { createElement: h } = await import("react");
const { CanvasControls } = await import("../../../components/center-tabs/canvas/canvas-controls.tsx");
const { CanvasOverview } = await import("../../../components/center-tabs/canvas/canvas-overview.tsx");
const { HtmlThumbnail } = await import("../../../components/chat/messages/attachments/file-card-previews.tsx");
const { useCenterTabs } = await import("../../../lib/tabs/center-tabs-store.ts");
const { rowLayout, leaves } = await import("../../../lib/tabs/canvas/canvas-layout.ts");
const { useCenterBodySize } = await import("../../../lib/tabs/canvas/center-body-size.ts");
const { captureCanvasTransition, playCanvasTransition } = await import("../../../lib/tabs/canvas/canvas-transition.ts");
const { canvasPanesMoving, onCanvasMotionChange, setCanvasAnimating, setCanvasDragFlag } = await import("../../../lib/tabs/canvas/canvas-motion.ts");
const { setCanvasDragging } = await import("../../../lib/tabs/canvas/canvas-drag.ts");
const { setCanvasFullscreen } = await import("../../../lib/tabs/canvas/canvas-fullscreen.ts");
const { setRailSizing } = await import("../../../lib/tabs/canvas/rail-motion.ts");

function installManualRaf() {
  const realRaf = globalThis.requestAnimationFrame;
  const realCancel = globalThis.cancelAnimationFrame;
  const queue = new Map();
  let nextId = 1;
  globalThis.requestAnimationFrame = (cb) => {
    const id = nextId++;
    queue.set(id, cb);
    return id;
  };
  globalThis.cancelAnimationFrame = (id) => {
    queue.delete(id);
  };
  return {
    flush() {
      const batch = [...queue.entries()];
      queue.clear();
      for (const [, cb] of batch) cb(performance.now());
    },
    size: () => queue.size,
    restore() {
      globalThis.requestAnimationFrame = realRaf;
      globalThis.cancelAnimationFrame = realCancel;
    },
  };
}

afterEach(() => {
  setCanvasDragging(false);
  setCanvasAnimating(false);
  setCanvasDragFlag(false);
  setRailSizing("w4-test", false);
  document.documentElement.removeAttribute("data-canvas-fullscreen");
  document.documentElement.removeAttribute("data-canvas-dragging");
  document.body.innerHTML = "";
});

describe("Wave 4 Track C-A: Zero-React-Render split divider drag", () => {
  test("updates pane overlays, content panes, and dividers directly on DOM with 0 Zustand group mutations mid-drag, then commits once before deferred drag release", async () => {
    const raf = installManualRaf();
    try {
      const layout = rowLayout(["tab-a", "tab-b"], 0.5);
      const [paneA, paneB] = leaves(layout.root);
      useCenterBodySize.setState({ width: 1200, height: 800 });
      useCenterTabs.setState({
        tabs: [
          { id: "tab-a", kind: "session", sessionId: "sa", title: "Chat A" },
          { id: "tab-b", kind: "session", sessionId: "sb", title: "Chat B" },
        ],
        activeId: "tab-a",
        groups: [{
          id: "g-split",
          memberIds: ["tab-a", "tab-b"],
          visibleIds: ["tab-a", "tab-b"],
          focusedId: "tab-a",
          canvas: layout,
        }],
      });

      let groupWrites = 0;
      const unsub = useCenterTabs.subscribe((s, prev) => {
        if (s.groups !== prev.groups) groupWrites++;
      });

      const view = await render(h("div", { "data-canvas-root": "true" },
        h("div", { "data-center-tab-id": "tab-a", className: "center-pane-chat" }),
        h("div", { "data-center-tab-id": "tab-a", "data-peer-mirror": "true" }),
        h("div", { "data-center-tab-id": "tab-b" }),
        h(CanvasControls, { layout, targetId: "tab-a" }),
      ));
      const canvasRoot = view.container.querySelector("[data-canvas-root]");
      const contentA = canvasRoot.querySelector('.center-pane-chat[data-center-tab-id="tab-a"]');
      const peerMirrorA = canvasRoot.querySelector('[data-peer-mirror="true"][data-center-tab-id="tab-a"]');
      const contentB = canvasRoot.querySelector('[data-center-tab-id="tab-b"]');
      const divider = canvasRoot.querySelector("[data-canvas-divider]");
      const overlayA = canvasRoot.querySelector(`[data-canvas-pane="${paneA.id}"]`);
      const overlayB = canvasRoot.querySelector(`[data-canvas-pane="${paneB.id}"]`);
      assert.ok(divider && overlayA && overlayB, "divider and pane overlays exist");
      const initialWidthA = overlayA.style.width;

      // Pointerdown + 6 continuous drag moves across 6 frames.
      const pd = new window.Event("pointerdown", { bubbles: true, cancelable: true });
      Object.assign(pd, { button: 0, clientX: 600, clientY: 400 });
      await view.act(() => { divider.dispatchEvent(pd); });

      for (let step = 1; step <= 6; step++) {
        const pm = new window.Event("pointermove", { bubbles: true });
        Object.assign(pm, { buttons: 1, clientX: 600 + step * 25, clientY: 400 });
        await view.act(() => {
          window.dispatchEvent(pm);
          raf.flush();
        });
      }

      assert.equal(groupWrites, 0, "mid-drag divider moves trigger ZERO Zustand group mutations / AppShell re-renders");
      assert.equal(canvasPanesMoving(), true, "canvas drag flag is active while dragging");
      assert.notEqual(overlayA.style.width, initialWidthA, "pane overlay inline calc() width updated directly on DOM");
      assert.ok(contentA.style.width.startsWith("calc("), "content pane A inline calc() width updated directly on DOM");
      assert.equal(peerMirrorA.style.width, contentA.style.width, "co-located DAG chat shell + peer wrapper share identical live drag box");
      assert.ok(contentB.style.left.startsWith("calc("), "content pane B inline calc() left updated directly on DOM");
      assert.equal(divider.getAttribute("aria-valuenow"), "50", "divider aria-valuenow is deferred during live drag frames");

      // Release pointer: commits ONCE to Zustand while drag flag is still held,
      // syncs aria-valuenow once on drag end, then clears data-canvas-dragging
      // cleanly on the next rAF (killing onpointerup FrcL cliff).
      const pu = new window.Event("pointerup", { bubbles: true });
      await view.act(() => { window.dispatchEvent(pu); });
      assert.ok(Number(divider.getAttribute("aria-valuenow")) > 50, "divider aria-valuenow syncs on pointerup");
      assert.equal(groupWrites, 1, "release commits final layout to Zustand exactly once");
      assert.equal(document.documentElement.hasAttribute("data-canvas-dragging"), true, "drag-gating stays active during pointerup commit");

      await view.act(() => { raf.flush(); });
      assert.equal(document.documentElement.hasAttribute("data-canvas-dragging"), false, "drag flag releases cleanly on post-commit animation frame");
      assert.equal(canvasPanesMoving(), false);

      unsub();
      await view.unmount();
    } finally {
      raf.restore();
    }
  });
});

describe("Wave 4 Track C-A: Zero wasted full-chat ghostOf() clones in captureCanvasTransition", () => {
  test("skips cloning staying chat panes on live dock (enters), noGhosts, and staying options while still cloning leaving panes", () => {
    const root = document.createElement("div");
    root.setAttribute("data-canvas-root", "true");
    root.getBoundingClientRect = () => ({ left: 0, top: 0, width: 1000, height: 600, right: 1000, bottom: 600 });
    const chatPane = document.createElement("div");
    chatPane.setAttribute("data-center-tab-id", "chat-1");
    chatPane.innerHTML = '<div class="chat-area"><div class="chat-messages"><p>Rich chat</p></div></div>';
    chatPane.getBoundingClientRect = () => ({ left: 0, top: 0, width: 1000, height: 600, right: 1000, bottom: 600 });
    const peerPane = document.createElement("div");
    peerPane.setAttribute("data-center-tab-id", "peer-2");
    peerPane.textContent = "Peer pane";
    peerPane.getBoundingClientRect = () => ({ left: 500, top: 0, width: 500, height: 600, right: 1000, bottom: 600 });
    root.append(chatPane, peerPane);
    document.body.append(root);

    let chatClones = 0;
    let peerClones = 0;
    const origChatClone = chatPane.cloneNode.bind(chatPane);
    const origPeerClone = peerPane.cloneNode.bind(peerPane);
    chatPane.cloneNode = (...args) => { chatClones++; return origChatClone(...args); };
    peerPane.cloneNode = (...args) => { peerClones++; return origPeerClone(...args); };

    // 1. Live dock/split (`enters` non-empty, no `closing`): 0 clones of existing chat!
    captureCanvasTransition({ "new-tab": "right" });
    assert.equal(chatClones, 0, "live dock never clones staying chat pane");
    assert.equal(peerClones, 0);

    // 2. Explicit `noGhosts: true` (tile / unzoom / divider double-click equalize): 0 clones!
    captureCanvasTransition({}, { noGhosts: true });
    assert.equal(chatClones, 0, "noGhosts skips all ghost cloning");
    assert.equal(peerClones, 0);

    // 3. Explicit `staying: ["chat-1"]` (zoom / openAlone / arrange): chat-1 is never cloned,
    // while leaving peer-2 IS cloned for its fade-under ghost.
    captureCanvasTransition({}, { staying: ["chat-1"] });
    assert.equal(chatClones, 0, "staying chat pane is never cloned");
    assert.equal(peerClones, 1, "leaving non-staying pane is still cloned for fade-under ghost");

    // Cleanly drop pending capture.
    playCanvasTransition();
  });
});

describe("Wave 4 Track C-A: Fullscreen Frame-0 gating and batched exit settle", () => {
  test("activates canvasPanesMoving() BEFORE toggling data-canvas-fullscreen and batches exit DOM writes BEFORE post-paint motion release", () => {
    const raf = installManualRaf();
    try {
      const col = document.createElement("div");
      col.className = "center-col";
      col.getBoundingClientRect = () => ({ left: 260, top: 40, width: 900, height: 700, right: 1160, bottom: 740 });
      const body = document.createElement("div");
      body.className = "center-body";
      const chat = document.createElement("div");
      chat.className = "center-pane-chat";
      chat.setAttribute("data-fullscreen-target", "true");
      chat.getBoundingClientRect = () => ({ left: 260, top: 40, width: 900, height: 700, right: 1160, bottom: 740 });
      body.append(chat);
      col.append(body);
      document.body.append(col);

      const events = [];
      let lastAnim = null;
      body.animate = () => {
        const anim = {
          onfinish: null,
          cancel() { events.push("anim-cancel"); },
          reverse() { events.push("anim-reverse"); },
        };
        lastAnim = anim;
        events.push("anim-start");
        return anim;
      };
      const origSetAttr = document.documentElement.setAttribute.bind(document.documentElement);
      const origRemoveAttr = document.documentElement.removeAttribute.bind(document.documentElement);
      document.documentElement.setAttribute = (name, value) => {
        if (name === "data-canvas-fullscreen") events.push(`set-fs:moving=${canvasPanesMoving()}`);
        return origSetAttr(name, value);
      };
      document.documentElement.removeAttribute = (name) => {
        if (name === "data-canvas-fullscreen") events.push(`remove-fs:moving=${canvasPanesMoving()}`);
        return origRemoveAttr(name);
      };
      const unsub = onCanvasMotionChange(() => {
        events.push(`motion:${canvasPanesMoving()}`);
      });

      try {
        setCanvasFullscreen(true);
        assert.equal(events[0], "motion:true", "setCanvasAnimating(true) fires BEFORE setting data-canvas-fullscreen");
        assert.ok(events.includes("set-fs:moving=true"), "data-canvas-fullscreen is set while canvasPanesMoving() is already true");

        // Complete enter glide -> clears inline pins & cancels animation BEFORE motion:false on next rAF.
        events.length = 0;
        lastAnim.onfinish();
        assert.equal(body.style.top, "", "inline pin cleared synchronously before motion release");
        assert.equal(events.includes("anim-cancel"), true, "forwards WAAPI cancelled before motion release");
        assert.equal(canvasPanesMoving(), true, "motion release defers to post-layout rAF");
        raf.flush();
        assert.equal(canvasPanesMoving(), false, "motion releases cleanly on post-layout rAF");

        // Leave fullscreen -> removeAttribute + pin clear + anim cancel ALL happen before motion:false!
        events.length = 0;
        setCanvasFullscreen(false);
        assert.equal(events[0], "motion:true");
        events.length = 0;
        lastAnim.onfinish();
        assert.equal(events[0], "remove-fs:moving=true", "data-canvas-fullscreen removed while canvasPanesMoving() is still true");
        assert.equal(events[1], "anim-cancel", "WAAPI cancelled before waking motion-end observers");
        assert.equal(canvasPanesMoving(), true, "observers stay quiet until post-layout rAF");
        raf.flush();
        assert.equal(canvasPanesMoving(), false, "observers wake once on clean post-layout frame");
      } finally {
        unsub();
        document.documentElement.setAttribute = origSetAttr;
        document.documentElement.removeAttribute = origRemoveAttr;
      }
    } finally {
      raf.restore();
    }
  });
});

describe("Wave 4 Track C-A: Closed CanvasOverview & motion-gated chat resize observers", () => {
  test("closed CanvasOverview performs zero re-renders on tab/group mutations and gates ResizeObserver on motion", async () => {
    const src = readSource("components/center-tabs/canvas/canvas-overview.tsx");
    assert.match(src, /export function CanvasOverview\(\)[\s\S]*?if \(!mode\) return null;\s*return <CanvasOverviewOpen \/>;/, "closed CanvasOverview delegates tab/group subscriptions to CanvasOverviewOpen");
    assert.match(src, /viewportMoving\(\)/, "CanvasOverviewOpen gates ResizeObserver area updates while moving");
    assert.match(src, /onViewportMotionChange\(/, "CanvasOverviewOpen subscribes to unified viewport motion");

    let renders = 0;
    const Spy = () => {
      renders++;
      return h(CanvasOverview);
    };
    const view = await render(h(Spy));
    assert.equal(renders, 1);
    await view.act(() => {
      useCenterTabs.setState({
        tabs: [{ id: "t1", kind: "session", sessionId: "s1", title: "One" }],
        activeId: "t1",
        groups: [],
      });
      useCenterTabs.setState({
        tabs: [
          { id: "t1", kind: "session", sessionId: "s1", title: "One" },
          { id: "t2", kind: "session", sessionId: "s2", title: "Two" },
        ],
        activeId: "t2",
        groups: [],
      });
    });
    assert.equal(renders, 1, "closed CanvasOverview stays silent on tab/group updates");
    assert.equal(view.container.querySelector("[data-canvas-overview]"), null);
    await view.unmount();
  });

  test("FileCardPreviews useWidth delivers first width immediately, clears stale pending on drag-back, and flushes once on post-paint rAF", async () => {
    const raf = installManualRaf();
    const origIO = globalThis.IntersectionObserver;
    const origFetch = globalThis.fetch;
    globalThis.IntersectionObserver = class {
      constructor(cb) { this._cb = cb; }
      observe() { this._cb([{ isIntersecting: true }]); }
      disconnect() {}
    };
    globalThis.fetch = async () => new Response("", { status: 200 });

    const beforeInstances = new Set(resizeObservers.instances);
    const view = await render(h(HtmlThumbnail, { path: "/work/demo.html", sessionId: "s1" }));
    try {
      await view.act(() => new Promise((resolve) => setTimeout(resolve, 10)));
      const ro = [...resizeObservers.instances].find((inst) => !beforeInstances.has(inst));
      assert.ok(ro, "HtmlThumbnail attaches ResizeObserver");

      // Initial measurement applies immediately so first paint is never delayed.
      await view.act(() => {
        ro.callback([{ contentBoxSize: [{ inlineSize: 320 }], contentRect: { width: 320 } }]);
      });
      const iframe = view.container.querySelector("iframe");
      assert.ok(iframe, "iframe renders immediately on initial width");
      assert.equal(iframe.style.transform, `scale(${320 / 1280})`);

      // Drag out to 360 and back to 320 before release -> stale pending (360) must clear!
      setCanvasDragFlag(true);
      await view.act(() => {
        ro.callback([{ contentBoxSize: [{ inlineSize: 360 }], contentRect: { width: 360 } }]);
        ro.callback([{ contentBoxSize: [{ inlineSize: 320 }], contentRect: { width: 320 } }]);
      });
      await view.act(() => {
        setCanvasDragFlag(false);
        raf.flush();
      });
      assert.equal(iframe.style.transform, `scale(${320 / 1280})`, "dragging out and back to initial width never flushes stale intermediate width");

      // Start canvas drag -> rapid width changes must NOT trigger per-pixel re-renders!
      setCanvasDragFlag(true);
      for (const w of [310, 290, 270, 256]) {
        await view.act(() => {
          ro.callback([{ contentBoxSize: [{ inlineSize: w }], contentRect: { width: w } }]);
        });
      }
      assert.equal(iframe.style.transform, `scale(${320 / 1280})`, "mid-drag pixel widths are deferred without re-rendering");

      // Motion settles -> deferred to next rAF (NOT synchronous inside motion-end callback!),
      // and rapid stop -> restart -> stop preserves pending and flushes once at final 256px!
      await view.act(() => { setCanvasDragFlag(false); });
      assert.equal(iframe.style.transform, `scale(${320 / 1280})`, "settle commit defers to post-paint rAF");
      await view.act(() => { setCanvasDragFlag(true); });
      await view.act(() => { raf.flush(); });
      assert.equal(iframe.style.transform, `scale(${320 / 1280})`, "restarted motion cancels pending settle rAF");
      await view.act(() => {
        setCanvasDragFlag(false);
        raf.flush();
      });
      assert.equal(iframe.style.transform, `scale(${256 / 1280})`, "final width commits cleanly on post-paint settle rAF");
    } finally {
      await view.unmount();
      globalThis.IntersectionObserver = origIO;
      globalThis.fetch = origFetch;
      raf.restore();
    }
  });

  test("PeerSessionPane reads ResizeObserver borderBoxSize without offsetHeight and gates during rail/canvas/window motion", () => {
    const src = readSource("components/chat/pane/peer-session-pane.tsx");
    assert.match(src, /entry\?\.borderBoxSize\?\.\[0\]\?\.blockSize/, "reads borderBoxSize from ResizeObserverEntry instead of forcing offsetHeight");
    assert.match(src, /visibleComposerHeight\(target, observed\)/, "passes observed height once to visibleComposerHeight");
    assert.match(src, /viewportMoving\(\)/, "gates peer composer ResizeObserver during rail, canvas, and window motion via unified viewportMoving()");
    assert.match(src, /onViewportMotionChange\(/, "subscribes to unified viewport motion without duplicate resize timers");
  });
});
