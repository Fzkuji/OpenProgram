// Wave 3-A regression tests (#375 / #373 / #353 #6):
// 1. ROW_SELECTOR matches main-chat `#messages-mount > .msg-slot` as well as
//    peer split-pane direct `.chat-messages > .msg-slot`, closing the live 68px
//    scrolled-up resize anchor drift.
// 2. Multi-pane simultaneous settle batches ALL panes across strict phases:
//      Phase 1 (pre-clear reads) -> Phase 2 (removeAttribute writes) ->
//      Phase 3 (post-clear anchor reads ONLY for scrolled-up panes) ->
//      Phase 4a (scrollTop / will-change / measurePartsAgain writes) ->
//      Phase 4b (React state commits)
//    producing 0 post-clear layout reads when panes sit at bottom and 0
//    interleaved write-then-read forced layouts across 2 panes when scrolled up.
// 3. O(log N) findVisibleAnchor with hidden/zero-rect row fallback, and 0
//    redundant `.chat-text` / `clientWidth` reads when width did not change.
import assert from "node:assert/strict";
import { afterEach, describe, test } from "node:test";
import { createElement as h, useRef } from "react";

import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
  },
});
installDom();
if (typeof document.getSelection !== "function") {
  document.getSelection = () => null;
}

const resizeObservers = [];
globalThis.ResizeObserver = class MockRO {
  constructor(cb) {
    this.cb = cb;
    this.targets = new Set();
    resizeObservers.push(this);
  }
  observe(el) { this.targets.add(el); }
  unobserve(el) { this.targets.delete(el); }
  disconnect() { this.targets.clear(); }
  fire(entries) { this.cb(entries, this); }
};
window.ResizeObserver = globalThis.ResizeObserver;

const {
  useMessageViewport,
  WIDTH_SETTLING_ATTR,
  ROW_SELECTOR,
  findVisibleAnchor,
} = await import("../../components/chat/messages/list/use-message-viewport.ts");
const { setRailSizing, resetWindowResizeStateForTests } = await import("../../lib/tabs/canvas/rail-motion.ts");

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function buildChatPane({
  id,
  useMessagesMount,
  rowCount,
  rowHeight = 100,
  viewportHeight = 600,
  viewportTop = 40,
  initialWidth = 1094,
  initialScrollTop = 0,
  shiftOnClearPx = 0,
  trace = null,
}) {
  const area = document.createElement("div");
  area.id = id;
  area.className = "chat-area";

  let width = initialWidth;
  let scrollTop = initialScrollTop;
  let clearedShift = 0;
  let scrollHeight = rowCount * rowHeight;

  const list = document.createElement("div");
  list.className = "chat-messages";
  Object.defineProperty(list, "scrollHeight", {
    configurable: true,
    get: () => {
      trace?.push({ pane: id, kind: "read", op: "list.scrollHeight" });
      return scrollHeight;
    },
  });

  let host = list;
  if (useMessagesMount) {
    const mount = document.createElement("div");
    mount.id = "messages-mount";
    mount.style.display = "contents";
    list.append(mount);
    host = mount;
  }

  let rowRectReads = 0;
  const rows = [];
  for (let i = 0; i < rowCount; i += 1) {
    const slot = document.createElement("div");
    slot.className = "msg-slot";
    slot.dataset.msgSlot = `${id}-r${i}`;
    const text = document.createElement("div");
    text.className = "chat-text";
    Object.defineProperty(text, "offsetHeight", {
      configurable: true,
      get: () => {
        trace?.push({ pane: id, kind: "read", op: "chatText.offsetHeight" });
        return rowHeight;
      },
    });
    slot.append(text);
    slot.getBoundingClientRect = () => {
      rowRectReads += 1;
      trace?.push({ pane: id, kind: "read", op: "row.rect", row: i });
      const top = viewportTop + i * rowHeight + clearedShift - scrollTop;
      return { top, bottom: top + rowHeight, left: 0, right: width, width, height: rowHeight };
    };
    host.append(slot);
    rows.push(slot);
  }

  Object.defineProperty(area, "clientWidth", {
    configurable: true,
    get: () => {
      trace?.push({ pane: id, kind: "read", op: "area.clientWidth" });
      return width;
    },
  });
  Object.defineProperty(area, "clientHeight", {
    configurable: true,
    get: () => {
      trace?.push({ pane: id, kind: "read", op: "area.clientHeight" });
      return viewportHeight;
    },
  });
  Object.defineProperty(area, "scrollHeight", {
    configurable: true,
    get: () => {
      trace?.push({ pane: id, kind: "read", op: "area.scrollHeight" });
      return scrollHeight;
    },
  });
  Object.defineProperty(area, "scrollTop", {
    configurable: true,
    get: () => scrollTop,
    set: (next) => {
      trace?.push({ pane: id, kind: "write", op: "area.scrollTop", value: next });
      scrollTop = Math.max(0, Math.min(Math.max(0, scrollHeight - viewportHeight), next));
    },
  });
  area.getBoundingClientRect = () => {
    trace?.push({ pane: id, kind: "read", op: "area.rect" });
    return { top: viewportTop, bottom: viewportTop + viewportHeight, left: 0, right: width, width, height: viewportHeight };
  };

  const origRemoveAttr = area.removeAttribute.bind(area);
  area.removeAttribute = (name) => {
    if (name === WIDTH_SETTLING_ATTR && area.hasAttribute(WIDTH_SETTLING_ATTR)) {
      trace?.push({ pane: id, kind: "write", op: "removeAttribute" });
      clearedShift += shiftOnClearPx;
      scrollHeight += shiftOnClearPx;
    }
    return origRemoveAttr(name);
  };

  area.append(list);
  document.body.append(area);

  return {
    area,
    list,
    rows,
    setWidth(next) { width = next; },
    getScrollTop() { return scrollTop; },
    getRowRectReads() { return rowRectReads; },
    resetRowRectReads() { rowRectReads = 0; },
    visibleDelta(rowIndex) {
      return rows[rowIndex].getBoundingClientRect().top - viewportTop;
    },
  };
}

afterEach(() => {
  resetWindowResizeStateForTests();
  resizeObservers.length = 0;
  document.body.innerHTML = "";
});

describe("Wave 3-A: use-message-viewport anchor parity & multi-pane settle batching", () => {
  test("ROW_SELECTOR matches main-chat #messages-mount > .msg-slot and peer direct .msg-slot", () => {
    const main = buildChatPane({ id: "main-sel", useMessagesMount: true, rowCount: 4 });
    const peer = buildChatPane({ id: "peer-sel", useMessagesMount: false, rowCount: 4 });
    assert.equal(main.list.querySelectorAll(ROW_SELECTOR).length, 4);
    assert.equal(peer.list.querySelectorAll(ROW_SELECTOR).length, 4);
  });

  test("scrolled-up main chat (#messages-mount > .msg-slot) holds exact 0px anchor drift across 288->648->288px rail drag (#373)", async () => {
    // 60 rows * 100px = 6000px total; scrolled to 40% (2395.4px) so row 24 sits at +4.6px below viewportTop.
    const pane = buildChatPane({
      id: "chatArea",
      useMessagesMount: true,
      rowCount: 60,
      rowHeight: 100,
      viewportHeight: 600,
      viewportTop: 40,
      initialWidth: 1094,
      initialScrollTop: 2395.4,
      shiftOnClearPx: 68,
    });
    const nodes = pane.rows.map((r) => ({ kind: "row", id: r.dataset.msgSlot }));
    const startDelta = pane.visibleDelta(24);
    assert.ok(Math.abs(startDelta - 4.6) < 0.01, `expected startDelta ~4.6px, got ${startDelta}`);

    function Harness() {
      const areaRef = useRef(pane.area);
      useMessageViewport("main-chat", nodes, true, areaRef);
      return null;
    }

    const view = await render(h(Harness));
    const token = Symbol("right-rail-drag");
    try {
      const ro = resizeObservers.find((o) => o.targets.has(pane.area));
      assert.ok(ro);

      // Simulate right-rail drag 288 -> 648 -> 288px (pane width 1094 -> 734 -> 1094).
      setRailSizing(token, true);
      assert.equal(pane.area.hasAttribute(WIDTH_SETTLING_ATTR), true);
      pane.setWidth(734);
      ro.fire([{ target: pane.area, contentRect: { width: 734, height: 600 } }]);
      pane.setWidth(1094);
      ro.fire([{ target: pane.area, contentRect: { width: 1094, height: 600 } }]);

      pane.resetRowRectReads();
      setRailSizing(token, false);
      await view.act(() => wait(160));

      assert.equal(pane.area.hasAttribute(WIDTH_SETTLING_ATTR), false, "settling attribute cleared");
      assert.ok(
        pane.getRowRectReads() <= 10,
        `binary search locates visible anchor in O(log N) rect reads (got ${pane.getRowRectReads()} for 60 rows)`,
      );

      // Exact +68px compensation holds row 24 at +4.6px (0.0px drift instead of 68px jump!).
      assert.ok(Math.abs(pane.getScrollTop() - (2395.4 + 68)) < 0.01);
      const endDelta = pane.visibleDelta(24);
      assert.ok(
        Math.abs(endDelta - startDelta) < 0.01,
        `expected 0px anchor drift across drag settle (start=${startDelta}, end=${endDelta})`,
      );
    } finally {
      setRailSizing(token, false);
      await view.unmount();
    }
  });

  test("2-pane simultaneous settle at bottom performs ZERO post-clear DOM layout reads (0 FrcS / 0 FrcL)", async () => {
    const trace = [];
    const main = buildChatPane({
      id: "main-pane",
      useMessagesMount: true,
      rowCount: 30,
      rowHeight: 100,
      viewportHeight: 600,
      initialWidth: 640,
      initialScrollTop: 2400, // exact bottom: 3000 - 2400 - 600 = 0
      shiftOnClearPx: 40,
      trace,
    });
    const peer = buildChatPane({
      id: "peer-pane",
      useMessagesMount: false,
      rowCount: 30,
      rowHeight: 100,
      viewportHeight: 600,
      initialWidth: 640,
      initialScrollTop: 2400,
      shiftOnClearPx: 40,
      trace,
    });

    function DualHarness() {
      const mainRef = useRef(main.area);
      const peerRef = useRef(peer.area);
      useMessageViewport("main-b", [], true, mainRef);
      useMessageViewport("peer-b", [], true, peerRef);
      return null;
    }

    const view = await render(h(DualHarness));
    const token = Symbol("dual-bottom-drag");
    try {
      const mainRo = resizeObservers.find((o) => o.targets.has(main.area));
      const peerRo = resizeObservers.find((o) => o.targets.has(peer.area));
      setRailSizing(token, true);
      main.setWidth(520);
      peer.setWidth(520);
      mainRo.fire([{ target: main.area, contentRect: { width: 520, height: 600 } }]);
      peerRo.fire([{ target: peer.area, contentRect: { width: 520, height: 600 } }]);

      const origRaf = globalThis.requestAnimationFrame;
      const origCancelRaf = globalThis.cancelAnimationFrame;
      const pendingRafs = new Map();
      let nextRaf = 1;
      globalThis.requestAnimationFrame = (cb) => {
        const id = nextRaf++;
        pendingRafs.set(id, cb);
        return id;
      };
      globalThis.cancelAnimationFrame = (id) => { pendingRafs.delete(id); };
      try {
        trace.length = 0;
        setRailSizing(token, false);
        await view.act(() => wait(160));

        assert.equal(main.area.hasAttribute(WIDTH_SETTLING_ATTR), false);
        assert.equal(peer.area.hasAttribute(WIDTH_SETTLING_ATTR), false);

        const firstClearIdx = trace.findIndex((e) => e.op === "removeAttribute");
        assert.ok(firstClearIdx >= 0, "both panes cleared data-width-settling");
        const postClearReads = trace.slice(firstClearIdx + 1).filter((e) => e.kind === "read");
        assert.deepEqual(
          postClearReads,
          [],
          "when both panes sit at bottom, ZERO layout reads may occur synchronously after removeAttribute(data-width-settling)",
        );
        // Phase 1 must never read .chat-text offsetHeight before removeAttribute.
        assert.deepEqual(trace.filter((e) => e.op === "chatText.offsetHeight"), []);
      } finally {
        globalThis.requestAnimationFrame = origRaf;
        globalThis.cancelAnimationFrame = origCancelRaf;
      }
    } finally {
      setRailSizing(token, false);
      await view.unmount();
    }
  });

  test("2-pane simultaneous scrolled-up settle batches Phase 1 reads -> Phase 2 clears -> Phase 3 reads -> Phase 4 scrollTop writes with 0 interleaving and 0px drift", async () => {
    const trace = [];
    const main = buildChatPane({
      id: "main-up",
      useMessagesMount: true,
      rowCount: 50,
      rowHeight: 100,
      viewportHeight: 600,
      viewportTop: 40,
      initialWidth: 640,
      initialScrollTop: 1995.4, // row 20 at +4.6px
      shiftOnClearPx: 68,
      trace,
    });
    const peer = buildChatPane({
      id: "peer-up",
      useMessagesMount: false,
      rowCount: 50,
      rowHeight: 100,
      viewportHeight: 600,
      viewportTop: 40,
      initialWidth: 640,
      initialScrollTop: 1512, // row 15 at -12px (intersects top)
      shiftOnClearPx: -42,
      trace,
    });
    const mainStart = main.visibleDelta(20);
    const peerStart = peer.visibleDelta(15);

    function DualHarness() {
      const mainRef = useRef(main.area);
      const peerRef = useRef(peer.area);
      useMessageViewport("main-u", [], true, mainRef);
      useMessageViewport("peer-u", [], true, peerRef);
      return null;
    }

    const view = await render(h(DualHarness));
    const token = Symbol("dual-up-drag");
    try {
      const mainRo = resizeObservers.find((o) => o.targets.has(main.area));
      const peerRo = resizeObservers.find((o) => o.targets.has(peer.area));
      setRailSizing(token, true);
      main.setWidth(500);
      peer.setWidth(500);
      mainRo.fire([{ target: main.area, contentRect: { width: 500, height: 600 } }]);
      peerRo.fire([{ target: peer.area, contentRect: { width: 500, height: 600 } }]);

      const origRaf = globalThis.requestAnimationFrame;
      const origCancelRaf = globalThis.cancelAnimationFrame;
      const pendingRafs = new Map();
      let nextRaf = 1;
      globalThis.requestAnimationFrame = (cb) => {
        const id = nextRaf++;
        pendingRafs.set(id, cb);
        return id;
      };
      globalThis.cancelAnimationFrame = (id) => { pendingRafs.delete(id); };
      try {
        trace.length = 0;
        setRailSizing(token, false);
        await view.act(() => wait(160));

        const clearIndices = trace.map((e, i) => (e.op === "removeAttribute" ? i : -1)).filter((i) => i >= 0);
        const scrollWriteIndices = trace.map((e, i) => (e.op === "area.scrollTop" ? i : -1)).filter((i) => i >= 0);
        assert.equal(clearIndices.length, 2, "both panes cleared data-width-settling in one batch");
        assert.equal(scrollWriteIndices.length, 2, "both scrolled-up panes compensated scrollTop");

        // Phase 2 strictness: NO read may occur between Pane 1's removeAttribute and Pane 2's removeAttribute!
        const betweenClears = trace.slice(clearIndices[0] + 1, clearIndices[1]);
        assert.deepEqual(betweenClears, [], "all removeAttribute writes execute consecutively without interleaved reads");

        // Phase 3 -> Phase 4 strictness: ALL post-clear reads finish BEFORE the first scrollTop write!
        const readsAfterScrollWrite = trace.slice(scrollWriteIndices[0] + 1).filter((e) => e.kind === "read");
        assert.deepEqual(readsAfterScrollWrite, [], "zero synchronous DOM layout reads occur after Phase-4 scrollTop writes begin");

        // Phase 1 must NEVER read .chat-text offsetHeight before removeAttribute (would unlock off-screen content-visibility:auto slots!).
        assert.deepEqual(
          trace.filter((e) => e.op === "chatText.offsetHeight"),
          [],
          "Phase 1 & synchronous settle must never read .chat-text offsetHeight before paint",
        );

        // Exact 0px drift on BOTH main (#messages-mount) AND peer panes!
        assert.ok(Math.abs(main.visibleDelta(20) - mainStart) < 0.01, "main pane holds exact 0px anchor drift");
        assert.ok(Math.abs(peer.visibleDelta(15) - peerStart) < 0.01, "peer pane holds exact 0px anchor drift");

        // Releasing the post-paint frame runs the deferred >4000px tall-block repaint scan cleanly.
        assert.ok(pendingRafs.size >= 2, "tall-block repaint scans wait for post-paint frame");
        await view.act(async () => {
          const queued = [...pendingRafs.values()];
          pendingRafs.clear();
          for (const cb of queued) cb(performance.now());
          await wait(10);
        });
        assert.ok(
          trace.some((e) => e.op === "chatText.offsetHeight"),
          "post-paint afterNextPaint runs tall-block .chat-text scan after layout settles",
        );
      } finally {
        globalThis.requestAnimationFrame = origRaf;
        globalThis.cancelAnimationFrame = origCancelRaf;
      }
    } finally {
      setRailSizing(token, false);
      await view.unmount();
    }
  });

  test("skips clientWidth and .chat-text offsetHeight reads when width did not change during motion", async () => {
    const trace = [];
    const pane = buildChatPane({
      id: "unchanged-pane",
      useMessagesMount: true,
      rowCount: 60, // 6000px > 4000px tall transcript
      rowHeight: 100,
      viewportHeight: 600,
      initialWidth: 900,
      initialScrollTop: 5400, // at bottom
      trace,
    });

    function Harness() {
      const areaRef = useRef(pane.area);
      useMessageViewport("unchanged-chat", [], true, areaRef);
      return null;
    }

    const view = await render(h(Harness));
    const token = Symbol("unchanged-motion");
    try {
      setRailSizing(token, true);
      trace.length = 0;
      setRailSizing(token, false);
      await view.act(() => wait(160));

      assert.equal(pane.area.hasAttribute(WIDTH_SETTLING_ATTR), false);
      const clientWidthReads = trace.filter((e) => e.op === "area.clientWidth");
      const chatTextReads = trace.filter((e) => e.op === "chatText.offsetHeight");
      assert.equal(clientWidthReads.length, 0, "unchanged width skips clientWidth read on settle");
      assert.equal(chatTextReads.length, 0, "unchanged width skips .chat-text offsetHeight scan on settle");
    } finally {
      setRailSizing(token, false);
      await view.unmount();
    }
  });

  test("findVisibleAnchor handles 120 rows in O(log N) and falls back cleanly past zero-rect hidden rows", () => {
    const pane = buildChatPane({
      id: "bsearch-pane",
      useMessagesMount: true,
      rowCount: 120,
      rowHeight: 80,
      viewportHeight: 600,
      viewportTop: 50,
      initialScrollTop: 4040, // row 50 spans [10, 90] relative to viewport -> bottom=90 > 50
    });
    pane.resetRowRectReads();
    const hit = findVisibleAnchor(pane.list, 50);
    assert.equal(hit?.el, pane.rows[50]);
    assert.ok(pane.getRowRectReads() <= 10, `expected <= 10 rect reads for 120 rows, got ${pane.getRowRectReads()}`);

    // Make row 60 (binary-search midpoint) a hidden zero-rect row and ensure fallback still finds row 50!
    pane.rows[60].getBoundingClientRect = () => ({ top: 0, bottom: 0, left: 0, right: 0, width: 0, height: 0 });
    const hitWithHidden = findVisibleAnchor(pane.list, 50);
    assert.equal(hitWithHidden?.el, pane.rows[50]);
  });

  test("motion resume overlapping settle timer never deadlocks data-width-settling (#384)", async () => {
    const pane = buildChatPane({
      id: "deadlock-pane",
      useMessagesMount: true,
      rowCount: 20,
      rowHeight: 100,
      viewportHeight: 600,
      initialWidth: 900,
      initialScrollTop: 1400,
    });
    function Harness() {
      const areaRef = useRef(pane.area);
      useMessageViewport("deadlock-chat", [], true, areaRef);
      return null;
    }
    const view = await render(h(Harness));
    const token = Symbol("overlap-drag");
    try {
      const ro = resizeObservers.find((o) => o.targets.has(pane.area));
      // Direct width resize arms settle timer, then motion starts right before it fires, then releases.
      pane.setWidth(760);
      await view.act(() => {
        ro.fire([{ target: pane.area, contentRect: { width: 760, height: 600 } }]);
      });
      assert.equal(pane.area.hasAttribute(WIDTH_SETTLING_ATTR), true);
      setRailSizing(token, true);
      await view.act(() => wait(140));
      assert.equal(pane.area.hasAttribute(WIDTH_SETTLING_ATTR), true, "stays settling while motion is active");
      setRailSizing(token, false);
      await view.act(() => wait(160));
      assert.equal(pane.area.hasAttribute(WIDTH_SETTLING_ATTR), false, "re-arms and clears cleanly after motion ends");
    } finally {
      setRailSizing(token, false);
      await view.unmount();
    }
  });
});
