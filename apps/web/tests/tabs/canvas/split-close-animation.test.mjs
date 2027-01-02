/** Regression tests for split-pane close animation fixes (#303 / #304):
 *  1. Fold branch restores ghost scrollTop (unpruned, peer pruned, and main #messages-mount pruned)
 *  2. Ghost prepend + scroll restoration happen BEFORE any WAAPI animate() call (zero seam lag)
 *  3. 2->1 split dissolution stamps & reliably cleans up data-canvas-leaving-split, survivor zIndex,
 *     rounded clipPath, and 16px -> 10px borderRadius morph (including on interruption)
 *  4. Held closing file pane [data-file-pane-leaving] re-places against post-commit origin with zIndex: 0
 *  5. Empty split pane close ghosts the empty card cleanly without its traffic-light handle
 *  6. CSS & menu contracts: [data-canvas-leaving-split], 22px page-surface clearance, use-tab-menu capture
 *  7. useChatAreaStick snaps newly arriving chats immediately during canvasPanesMoving() without commit reads
 *  8. MessageList clears stale waitedSession so pre-loaded split swaps never flash .session-enter */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import test, { describe } from "node:test";
import { installLoader, webRoot } from "../../_support/load.mjs";
import { installDom, render, resizeObservers } from "../../_support/dom.mjs";

const WEB_ROOT = fileURLToPath(webRoot);

installLoader({
  stubs: {
    "lucide-react": "export default {};",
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
if (!globalThis.CSS) globalThis.CSS = { escape: (s) => String(s) };

const rectMap = new WeakMap();
const styleMap = new WeakMap();
const setRect = (el, r) => rectMap.set(el, new DOMRect(r.left ?? 0, r.top ?? 0, r.width ?? 0, r.height ?? 0));
const setStyleMock = (el, s) => styleMap.set(el, s);

const proto = Object.getPrototypeOf(document.createElement("div"));
proto.getBoundingClientRect = function () {
  return rectMap.get(this) ?? new DOMRect(0, 0, 0, 0);
};
globalThis.getComputedStyle = window.getComputedStyle = (el) => {
  const custom = styleMap.get(el) ?? {};
  return {
    display: custom.display ?? (el?.style?.display === "none" ? "none" : "block"),
    position: custom.position ?? el?.style?.position ?? "static",
    borderRadius: custom.borderRadius ?? el?.style?.borderRadius ?? "",
    paddingBottom: custom.paddingBottom ?? "0px",
    getPropertyValue: (k) => custom[k] ?? "",
  };
};

let animEvents = [];
proto.animate = function (keyframes, options) {
  const root = this.closest?.("[data-canvas-root]") ?? document.querySelector("[data-canvas-root]");
  const ghostMounted = Boolean(root?.querySelector("[data-canvas-ghost]"));
  const ghostScrollTop = root?.querySelector("[data-canvas-ghost] .chat-area")?.scrollTop ?? null;
  let cancelled = false;
  let resolveFinished;
  const finished = new Promise((r) => { resolveFinished = r; });
  const entry = {
    el: this,
    keyframes,
    options,
    ghostMounted,
    ghostScrollTop,
    get cancelled() { return cancelled; },
    finishNow: () => resolveFinished?.(),
  };
  animEvents.push(entry);
  return {
    finished,
    cancel() { cancelled = true; },
  };
};

const { createElement: h, useRef } = await import("react");
const { captureCanvasTransition, playCanvasTransition } = await import("../../../lib/tabs/canvas/canvas-transition.ts");
const { setCanvasAnimating, canvasPanesMoving } = await import("../../../lib/tabs/canvas/canvas-motion.ts");
const { holdFilePane, hideHeldFilePane, releaseFilePane, heldFilePanes } = await import("../../../lib/tabs/panes/held-file-panes.ts");
const { useChatAreaStick } = await import("../../../components/chat/messages/list/use-chat-area-stick.ts");

function makeChatPane(tabId, { rows = 10, scrollTop = 2400, portalMount = false, radius = "16px" } = {}) {
  const pane = document.createElement("div");
  pane.className = portalMount ? "center-canvas-content center-pane-chat" : "center-canvas-content";
  pane.setAttribute("data-center-tab-id", tabId);
  if (radius) pane.style.borderRadius = radius;
  const area = document.createElement("div");
  area.className = "chat-area";
  Object.defineProperty(area, "scrollTop", { value: scrollTop, writable: true, configurable: true });
  Object.defineProperty(area, "clientHeight", { value: 600, configurable: true });
  const msgs = document.createElement("div");
  msgs.className = "chat-messages";
  let list = msgs;
  if (portalMount) {
    const welcome = document.createElement("div");
    welcome.id = "welcome-mount";
    const mount = document.createElement("div");
    mount.id = "messages-mount";
    mount.style.display = "contents";
    msgs.append(welcome, mount);
    list = mount;
  }
  for (let i = 0; i < rows; i++) {
    const row = document.createElement("div");
    row.className = "message";
    row.id = `msg-${tabId}-${i}`;
    row.textContent = `Row ${i}`;
    // 24px top padding offset on first child, 100px per row
    Object.defineProperty(row, "offsetTop", { value: 24 + i * 100, configurable: true });
    Object.defineProperty(row, "offsetHeight", { value: 100, configurable: true });
    list.append(row);
  }
  Object.defineProperty(msgs, "scrollHeight", { value: 24 + rows * 100 + 180, configurable: true });
  area.append(msgs);
  pane.append(area);
  return { pane, area, msgs, list };
}

function makeCanvas({ split = true, radius = "10px" } = {}) {
  const col = document.createElement("div");
  col.className = "center-col";
  if (split) col.setAttribute("data-split", "");
  setStyleMock(col, { borderRadius: radius });
  const root = document.createElement("div");
  root.setAttribute("data-canvas-root", "true");
  col.append(root);
  document.body.append(col);
  return { col, root, cleanup: () => col.remove() };
}

describe("Split-pane close animation fixes (#303 / #304)", () => {
  test("fold branch restores scrollTop on unpruned and #messages-mount pruned clones, and mounts/scrolls ghosts BEFORE any animate() calls", () => {
    animEvents = [];
    const { col, root, cleanup } = makeCanvas({ split: true });
    try {
      setRect(root, { left: 280, top: 40, width: 1346, height: 960 });
      const left = makeChatPane("tab-main", { rows: 60, scrollTop: 4200, portalMount: true });
      const right = makeChatPane("tab-peer", { rows: 12, scrollTop: 1850, portalMount: false });
      setRect(left.pane, { left: 287, top: 47, width: 662, height: 946 });
      setRect(right.pane, { left: 957, top: 47, width: 662, height: 946 });
      root.append(left.pane, right.pane);

      // Close left main chat (60 rows inside #messages-mount!) -> right pane expands to lone card.
      captureCanvasTransition({}, { closing: ["tab-main"] });
      assert.equal(left.list.children.length, 60, "live #messages-mount is never mutated during capture");

      // Commit 2->1 layout: remove data-split, shift root +8/+8, remove left, expand right.
      col.removeAttribute("data-split");
      setRect(root, { left: 288, top: 48, width: 1330, height: 944 });
      left.pane.remove();
      right.pane.style.borderRadius = "";
      setRect(right.pane, { left: 288, top: 48, width: 1330, height: 944 });

      playCanvasTransition();

      const ghost = root.querySelector("[data-canvas-ghost]");
      assert.ok(ghost, "closing pane ghost is mounted");
      const ghostRows = ghost.querySelectorAll(".message");
      assert.ok(ghostRows.length > 0 && ghostRows.length < 25,
        `#messages-mount rows pruned cleanly (got ${ghostRows.length} of 60)`);
      assert.equal(ghost.querySelector(".chat-area").scrollTop, 4200,
        "fold branch restores scrollTop on closing ghost");
      assert.equal(ghost.querySelector("[id]"), null, "all ids stripped from ghost");

      // Both move and fold animations saw ghost ALREADY mounted and scrolled before animate() ran!
      const moveAnim = animEvents.find((a) => a.el === right.pane);
      const foldAnim = animEvents.find((a) => a.el === ghost);
      assert.ok(moveAnim && foldAnim, "both move and fold animations started");
      assert.equal(moveAnim.ghostMounted, true, "ghost prepended BEFORE surviving pane animate()");
      assert.equal(moveAnim.ghostScrollTop, 4200, "ghost scrollTop restored BEFORE surviving pane animate()");

      // 2->1 dissolution chrome: data-canvas-leaving-split, survivor zIndex=1, borderRadius 16px->10px, rounded fold clip!
      assert.equal(col.hasAttribute("data-canvas-leaving-split"), true, "data-canvas-leaving-split stamped during 2->1 close");
      assert.equal(right.pane.style.zIndex, "1", "expanding survivor painted above zIndex:0 ghost");
      assert.equal(ghost.style.zIndex, "0", "folding ghost stays at zIndex:0");
      assert.equal(moveAnim.keyframes[0].borderRadius, "16px");
      assert.equal(moveAnim.keyframes[1].borderRadius, "10px");
      assert.deepEqual(foldAnim.keyframes.map((k) => k.clipPath), [
        "inset(0 0 0 0 round 16px)",
        "inset(0 100% 0 0 round 16px)",
      ]);

      // Interrupted transition cleans up stale data-canvas-leaving-split, zIndex, and ghosts cleanly!
      setRect(right.pane, { left: 288, top: 48, width: 1330, height: 944 });
      captureCanvasTransition({}, { noGhosts: true });
      setRect(right.pane, { left: 288, top: 48, width: 662, height: 944 });
      playCanvasTransition();
      assert.equal(col.hasAttribute("data-canvas-leaving-split"), false, "interrupted transition clears data-canvas-leaving-split");
      assert.equal(right.pane.style.zIndex, "", "interrupted transition restores survivor zIndex");
      assert.equal(root.querySelector("[data-canvas-ghost]"), null, "interrupted transition removes old ghost");
      assert.equal(moveAnim.cancelled, true, "interrupted transition cancels stale WAAPI animation");
    } finally {
      cleanup();
      setCanvasAnimating(false);
    }
  });

  test("held closing file pane re-places against post-commit origin with zIndex:0 (zero +8px/+8px shift)", () => {
    animEvents = [];
    const { col, root, cleanup } = makeCanvas({ split: true });
    try {
      setRect(root, { left: 280, top: 40, width: 1346, height: 960 });
      const chat = makeChatPane("tab-chat", { rows: 4, scrollTop: 0 });
      const fileWrap = document.createElement("div");
      fileWrap.style.display = "contents";
      const filePane = document.createElement("div");
      filePane.className = "center-canvas-content";
      filePane.setAttribute("data-file-pane-id", "file-1");
      filePane.setAttribute("data-page-surface", "");
      filePane.style.borderRadius = "16px";
      fileWrap.append(filePane);
      setRect(chat.pane, { left: 287, top: 47, width: 662, height: 946 });
      setRect(filePane, { left: 957, top: 47, width: 662, height: 946 });
      root.append(chat.pane, fileWrap);

      captureCanvasTransition({}, { closing: ["file-1"], held: ["file-1"] });

      // Simulate React committing 2->1 close: PersistentFilePanes placed leaving pane with stale pre-close origin (677px, 7px) and no zIndex.
      col.removeAttribute("data-split");
      setRect(root, { left: 288, top: 48, width: 1330, height: 944 });
      filePane.removeAttribute("data-file-pane-id");
      filePane.setAttribute("data-file-pane-leaving", "file-1");
      Object.assign(filePane.style, { position: "absolute", left: "677px", top: "7px", width: "662px", height: "946px" });
      setRect(chat.pane, { left: 288, top: 48, width: 1330, height: 944 });

      playCanvasTransition();

      assert.equal(root.querySelector("[data-canvas-ghost]"), null, "held file pane folds itself with zero clone");
      // Post-commit origin is (288, 48), file rect was (957, 47) -> exact offset is (669px, -1px), NOT stale (677px, 7px)!
      assert.equal(filePane.style.left, "669px", "held file pane re-placed against post-commit origin X");
      assert.equal(filePane.style.top, "-1px", "held file pane re-placed against post-commit origin Y");
      assert.equal(filePane.style.zIndex, "0", "held file pane lowered to zIndex:0 below expanding chat");
      assert.equal(chat.pane.style.zIndex, "1", "expanding chat sits above held file pane");
      const foldAnim = animEvents.find((a) => a.el === filePane);
      assert.ok(foldAnim, "held file pane animates fold");
      assert.deepEqual(foldAnim.keyframes.map((k) => k.clipPath), [
        "inset(0 0 0 0 round 16px)",
        "inset(0 0 0 100% round 16px)",
      ]);
    } finally {
      cleanup();
      setCanvasAnimating(false);
    }
  });

  test("closing an empty split pane ghosts its empty card cleanly without traffic-light handle", () => {
    animEvents = [];
    const { col, root, cleanup } = makeCanvas({ split: true });
    try {
      setRect(root, { left: 280, top: 40, width: 1346, height: 960 });
      const chat = makeChatPane("tab-chat", { rows: 4, scrollTop: 0 });
      const emptyPane = document.createElement("div");
      emptyPane.className = "pane";
      emptyPane.setAttribute("data-canvas-pane", "pane-empty");
      emptyPane.style.borderRadius = "12px";
      emptyPane.innerHTML = `<div class="empty">Empty</div><div class="handle"><div role="group"><button data-pane-light="close">x</button></div></div>`;
      setRect(chat.pane, { left: 287, top: 47, width: 662, height: 946 });
      setRect(emptyPane, { left: 956, top: 46, width: 664, height: 948 });
      root.append(chat.pane, emptyPane);

      captureCanvasTransition({}, { closing: ["pane-empty"] });
      col.removeAttribute("data-split");
      setRect(root, { left: 288, top: 48, width: 1330, height: 944 });
      emptyPane.remove();
      setRect(chat.pane, { left: 288, top: 48, width: 1330, height: 944 });

      playCanvasTransition();

      const ghost = root.querySelector("[data-canvas-ghost]");
      assert.ok(ghost, "empty split pane produces a folding card ghost");
      assert.equal(ghost.querySelector(".empty")?.textContent, "Empty", "empty card body preserved");
      assert.equal(ghost.querySelector('[role="group"]'), null, "traffic-light handle stripped from ghost");
      const foldAnim = animEvents.find((a) => a.el === ghost);
      assert.ok(foldAnim, "empty pane ghost animates fold");
      assert.deepEqual(foldAnim.keyframes.map((k) => k.clipPath), [
        "inset(0 0 0 0 round 12px)",
        "inset(0 0 0 100% round 12px)",
      ]);
    } finally {
      cleanup();
      setCanvasAnimating(false);
    }
  });

  test("CSS & menu contracts preserve 22px clearance, [data-canvas-leaving-split], and tab-menu split close capture", () => {
    const layoutCss = readFileSync(join(WEB_ROOT, "app/styles/base/layout.css"), "utf8");
    const controlsCss = readFileSync(join(WEB_ROOT, "components/center-tabs/canvas/canvas-controls.module.css"), "utf8");
    const tabMenuTs = readFileSync(join(WEB_ROOT, "components/center-tabs/tab-actions/use-tab-menu.ts"), "utf8");
    const controlsTsx = readFileSync(join(WEB_ROOT, "components/center-tabs/canvas/canvas-controls.tsx"), "utf8");

    assert.match(layoutCss, /\[data-canvas-leaving-split\]/, "layout.css styles data-canvas-leaving-split");
    assert.match(controlsCss, /:global\(\[data-canvas-animating\]\) > \.pane:not\(\[data-canvas-ghost\]\)/,
      "empty pane ghosts stay visible under data-canvas-animating");
    assert.match(layoutCss, /\[data-canvas-leaving-split\] :is\(\[data-canvas-ghost\], \[data-file-pane-leaving\]\)\[data-page-surface\] \{\s*--split-handle-clearance: 22px;/,
      "page-surface ghosts and held file panes preserve 22px --split-handle-clearance");
    assert.match(tabMenuTs, /captureCanvasTransition\(\{\},\s*\{\s*closing:\s*\[tabId\]\s*\}\);\s*\n\s*ungroupTab\(tabId\)/,
      "removeMenuTabFromGroup captures split close transition before ungroupTab");
    assert.match(controlsTsx, /closing:\s*\[content \?\? paneId\]/,
      "CanvasControls.close passes paneId for empty panes");
  });

  test("useChatAreaStick snaps newly arriving session during active canvasPanesMoving() without commit reads, while staying quiet on subsequent mid-motion resizes", async () => {
    const origRaf = globalThis.requestAnimationFrame;
    const origCancel = globalThis.cancelAnimationFrame;
    const frames = new Map();
    let nextId = 1;
    globalThis.requestAnimationFrame = window.requestAnimationFrame = (cb) => {
      const id = nextId++;
      frames.set(id, cb);
      return id;
    };
    globalThis.cancelAnimationFrame = window.cancelAnimationFrame = (id) => {
      frames.delete(id);
    };

    let areaEl;
    let msgsEl;
    let layoutReads = 0;
    let scrollWrites = 0;
    let scrollHeight = 5000;
    let scrollTop = 0;

    function Host({ id }) {
      const areaRef = useRef(null);
      const colRef = useRef(null);
      useChatAreaStick(id, "m_last", true, { sessionId: id, areaRef, columnRef: colRef });
      return h(
        "div",
        {
          ref: (el) => {
            areaRef.current = el;
            areaEl = el;
            if (el && !Object.getOwnPropertyDescriptor(el, "scrollHeight")) {
              Object.defineProperties(el, {
                scrollHeight: { configurable: true, get: () => { layoutReads += 1; return scrollHeight; } },
                clientHeight: { configurable: true, get: () => { layoutReads += 1; return 600; } },
                clientWidth: { configurable: true, get: () => { layoutReads += 1; return 900; } },
                scrollTop: {
                  configurable: true,
                  get: () => scrollTop,
                  set: (v) => { scrollWrites += 1; scrollTop = Math.max(0, Math.min(scrollHeight - 600, v)); },
                },
              });
            }
          },
        },
        h("div", { ref: (el) => { colRef.current = el; msgsEl = el; } }),
      );
    }

    const view = await render(h(Host, { id: "chat-a" }));
    try {
      setRect(areaEl, { width: 662, height: 600 });
      setRect(msgsEl, { width: 662, height: 5000 });
      await view.act(async () => { resizeObservers.trigger(msgsEl); });
      assert.equal(scrollTop, 4400);

      // Simulate closing the left split pane: setCanvasAnimating(true) is ALREADY
      // active when the surviving right peer chat ("chat-b") swaps into #chatArea
      // (whose scrollTop starts at 0 for the newly swapped conversation).
      setCanvasAnimating(true);
      assert.equal(canvasPanesMoving(), true);
      scrollTop = 0;
      scrollHeight = 7200;
      layoutReads = 0;
      scrollWrites = 0;
      await view.rerender(h(Host, { id: "chat-b" }));
      assert.equal(layoutReads, 0, "arrival commit still performs 0 forced layout reads in useLayoutEffect");

      // Pre-paint ResizeObserver fires while canvasPanesMoving() is STILL true -> snaps to bottom immediately!
      setRect(areaEl, { width: 700, height: 600 });
      setRect(msgsEl, { width: 700, height: 7200 });
      await view.act(async () => { resizeObservers.trigger(msgsEl); });
      assert.equal(scrollTop, 6600, "surviving chat lands at latest on Frame 0 even while canvasPanesMoving()");
      assert.equal(frames.size, 0, "fallback rAF cancelled once pre-paint RO snapped");

      // Subsequent mid-animation resize ticks while canvasPanesMoving() stays true perform 0 reads/writes!
      layoutReads = 0;
      scrollWrites = 0;
      for (const w of [800, 950, 1100, 1250]) {
        setRect(areaEl, { width: w, height: 600 });
        setRect(msgsEl, { width: w, height: 7200 });
        resizeObservers.trigger(areaEl);
        resizeObservers.trigger(msgsEl);
      }
      assert.equal(layoutReads, 0, "subsequent mid-animation resizes stay 0 layout reads");
      assert.equal(scrollWrites, 0, "subsequent mid-animation resizes stay 0 scrollTop writes");

      // Fallback rAF path also snaps when ResizeObserver does not fire during canvasPanesMoving().
      scrollTop = 0;
      scrollHeight = 3600;
      await view.rerender(h(Host, { id: "chat-c" }));
      assert.equal(frames.size, 1);
      await view.act(async () => {
        for (const cb of [...frames.values()]) cb(performance.now());
        frames.clear();
      });
      assert.equal(scrollTop, 3000, "fallback rAF snaps newly arriving chat during canvasPanesMoving()");
    } finally {
      setCanvasAnimating(false);
      await view.unmount();
      globalThis.requestAnimationFrame = window.requestAnimationFrame = origRaf;
      globalThis.cancelAnimationFrame = window.cancelAnimationFrame = origCancel;
    }
  });

  test("MessageList clears stale waitedSession on pre-loaded session swap so already-visible split chats never flash .session-enter", () => {
    const src = readFileSync(join(WEB_ROOT, "components/chat/messages/list/message-list.tsx"), "utf8");
    assert.match(src, /const switched = sessionId !== prevFadeSession\.current \|\| !prevFadePaint\.current;/);
    assert.match(src, /if \(switched\) \{\s*\/\/[^\n]*\n\s*\/\/[^\n]*\n\s*waitedSession\.current = null;\s*lastFadedSession\.current = sessionId;\s*return;\s*\}/);
  });

  test("clonePane filters zero-height markers and sticky .msg-rail-anchor inside #messages-mount so bottom rows are never pushed off-screen (#309)", () => {
    animEvents = [];
    const { col, root, cleanup } = makeCanvas({ split: true });
    try {
      setRect(root, { left: 280, top: 40, width: 1346, height: 960 });
      // Case A: 14 flow .msg-slot rows + 2 zero-height spans + sticky .msg-rail-anchor (17 total children > 16!)
      const left14 = makeChatPane("tab-main-14", { rows: 14, scrollTop: 1200, portalMount: true });
      const span0 = document.createElement("span");
      const span1 = document.createElement("span");
      Object.defineProperty(span0, "offsetTop", { value: 0, configurable: true });
      Object.defineProperty(span0, "offsetHeight", { value: 0, configurable: true });
      Object.defineProperty(span1, "offsetTop", { value: 0, configurable: true });
      Object.defineProperty(span1, "offsetHeight", { value: 0, configurable: true });
      const railAnchor = document.createElement("div");
      railAnchor.className = "msg-rail-anchor";
      railAnchor.style.position = "sticky";
      // Live sticky offsetTop tracks scrollTop (1200), which previously triggered a=2 and h0=1200!
      Object.defineProperty(railAnchor, "offsetTop", { value: 1200, configurable: true });
      Object.defineProperty(railAnchor, "offsetHeight", { value: 0, configurable: true });
      left14.list.prepend(span0, span1, railAnchor);
      const right = makeChatPane("tab-peer", { rows: 4, scrollTop: 0 });
      setRect(left14.pane, { left: 287, top: 47, width: 662, height: 946 });
      setRect(right.pane, { left: 957, top: 47, width: 662, height: 946 });
      root.append(left14.pane, right.pane);

      captureCanvasTransition({}, { closing: ["tab-main-14"] });
      col.removeAttribute("data-split");
      setRect(root, { left: 288, top: 48, width: 1330, height: 944 });
      left14.pane.remove();
      setRect(right.pane, { left: 288, top: 48, width: 1330, height: 944 });
      playCanvasTransition();

      const ghost14 = root.querySelector("[data-canvas-ghost]");
      assert.ok(ghost14, "ghost created for 14-row main chat with sticky rail anchor");
      assert.equal(ghost14.querySelectorAll(".message").length, 14, "all 14 flow rows kept unpruned (non-flow children excluded from >16 threshold)");
      assert.equal(ghost14.querySelector(".chat-area").scrollTop, 1200, "scrollTop preserved");

      // Case B: 40 flow .msg-slot rows + sticky .msg-rail-anchor + non-zero sticky banner -> prunes cleanly without corrupting h0!
      col.setAttribute("data-split", "");
      setRect(root, { left: 280, top: 40, width: 1346, height: 960 });
      const left40 = makeChatPane("tab-main-40", { rows: 40, scrollTop: 3400, portalMount: true });
      const rail40 = document.createElement("div");
      rail40.className = "msg-rail-anchor";
      rail40.style.position = "sticky";
      Object.defineProperty(rail40, "offsetTop", { value: 3400, configurable: true });
      Object.defineProperty(rail40, "offsetHeight", { value: 0, configurable: true });
      const stickyBanner = document.createElement("div");
      stickyBanner.className = "sticky-overlay";
      stickyBanner.style.position = "sticky";
      Object.defineProperty(stickyBanner, "offsetTop", { value: 3400, configurable: true });
      Object.defineProperty(stickyBanner, "offsetHeight", { value: 32, configurable: true });
      const span40 = document.createElement("span");
      Object.defineProperty(span40, "offsetTop", { value: 0, configurable: true });
      Object.defineProperty(span40, "offsetHeight", { value: 0, configurable: true });
      left40.list.prepend(span40, rail40, stickyBanner);
      setRect(left40.pane, { left: 287, top: 47, width: 662, height: 946 });
      setRect(right.pane, { left: 957, top: 47, width: 662, height: 946 });
      root.append(left40.pane);

      captureCanvasTransition({}, { closing: ["tab-main-40"] });
      col.removeAttribute("data-split");
      setRect(root, { left: 288, top: 48, width: 1330, height: 944 });
      left40.pane.remove();
      setRect(right.pane, { left: 288, top: 48, width: 1330, height: 944 });
      playCanvasTransition();

      const ghost40 = root.querySelector("[data-canvas-ghost]");
      assert.ok(ghost40, "ghost created for 40-row pruned main chat");
      assert.equal(ghost40.querySelector(".msg-rail-anchor"), null, "sticky .msg-rail-anchor omitted from pruned ghost");
      assert.equal(ghost40.querySelector(".sticky-overlay"), null, "sticky overlay omitted from pruned ghost");
      const ghostMount = ghost40.querySelector(".chat-messages")?.children?.[1];
      const firstPad = ghostMount?.firstElementChild;
      const padH = Number.parseInt(firstPad?.style?.height || "0", 10);
      // Visible window starts around scrollTop 3400 - 200 = 3200 -> row ~31 (offsetTop 3124), so h0 = 3124 - 24 = 3100 (NOT 3400 pushing row 0 off-screen!).
      assert.ok(padH >= 2800 && padH <= 3300, `pruned top spacer matches true flow offset (got ${padH}px)`);
      assert.equal(ghost40.querySelector(".chat-area").scrollTop, 3400, "pruned ghost restores exact scrollTop");
      assert.ok(ghost40.querySelector(".message")?.textContent !== "Row 0", "pruned ghost renders visible bottom rows, not Row 0");
    } finally {
      cleanup();
      setCanvasAnimating(false);
    }
  });

  test("HeldFilePane stays mounted while folding when document release completes first, and unmounts when fold completes (#309)", () => {
    const tabA = { id: "file-clean", kind: "file", projectId: "p", path: "README.md" };
    const tabB = { id: "file-slow", kind: "file", projectId: "p", path: "deck.pptx" };
    const tabC = { id: "file-solo", kind: "file", projectId: "p", path: "solo.md" };
    const frame = { left: 669, top: -1, width: 662, height: 946 };

    try {
      // 1. Clean/preview file in split: release finishes at ~2ms BEFORE fold ends at 300ms -> MUST stay mounted at frame!
      holdFilePane(tabA, frame);
      assert.equal(heldFilePanes().find((e) => e.tab.id === "file-clean")?.frame, frame);
      releaseFilePane("file-clean");
      const afterEarlyRelease = heldFilePanes().find((e) => e.tab.id === "file-clean");
      assert.ok(afterEarlyRelease, "clean file pane stays mounted while folding after early release");
      assert.deepEqual(afterEarlyRelease.frame, frame, "frame preserved for 300ms fold animation");
      assert.equal(afterEarlyRelease.released, true);
      // Fold ends -> entry is now removed cleanly!
      hideHeldFilePane("file-clean");
      assert.equal(heldFilePanes().find((e) => e.tab.id === "file-clean"), undefined, "clean file pane unmounts once fold finishes");

      // 2. Slow Office save in split: fold finishes at 300ms BEFORE release finishes -> hides out of sight (frame: null), then removes on release.
      holdFilePane(tabB, frame);
      hideHeldFilePane("file-slow");
      const afterFold = heldFilePanes().find((e) => e.tab.id === "file-slow");
      assert.ok(afterFold, "saving file pane stays mounted out of sight after fold ends");
      assert.equal(afterFold.frame, null);
      releaseFilePane("file-slow");
      assert.equal(heldFilePanes().find((e) => e.tab.id === "file-slow"), undefined, "saving file pane unmounts once save releases");

      // 3. Non-split close (frame: null): release removes immediately.
      holdFilePane(tabC, null);
      releaseFilePane("file-solo");
      assert.equal(heldFilePanes().find((e) => e.tab.id === "file-solo"), undefined);
    } finally {
      hideHeldFilePane("file-clean");
      releaseFilePane("file-clean");
      hideHeldFilePane("file-slow");
      releaseFilePane("file-slow");
      releaseFilePane("file-solo");
    }
  });

  test("arrivals & entries elevate to zIndex:1 above leaving ghosts, and finish() waits on animations.finished before clearing leaving-split chrome (#309)", async () => {
    animEvents = [];
    const { col, root, cleanup } = makeCanvas({ split: true });
    try {
      setRect(root, { left: 280, top: 40, width: 1346, height: 960 });
      const left = makeChatPane("tab-left", { rows: 6, scrollTop: 300 });
      setRect(left.pane, { left: 287, top: 47, width: 662, height: 946 });
      root.append(left.pane);

      // Close left chat when right pane was empty -> an arrival pane (e.g. Launchpad/NTP) appears!
      captureCanvasTransition({}, { closing: ["tab-left"] });
      col.removeAttribute("data-split");
      setRect(root, { left: 288, top: 48, width: 1330, height: 944 });
      left.pane.remove();
      const arrival = document.createElement("div");
      arrival.className = "center-canvas-content";
      arrival.setAttribute("data-center-tab-id", "ntp-arrival");
      setRect(arrival, { left: 288, top: 48, width: 1330, height: 944 });
      root.append(arrival);

      playCanvasTransition();

      const ghost = root.querySelector("[data-canvas-ghost]");
      assert.ok(ghost, "leaving ghost mounted");
      assert.equal(arrival.style.zIndex, "1", "arriving pane elevated to zIndex:1 above leaving ghost");
      assert.equal(ghost.style.zIndex, "0", "leaving ghost remains at zIndex:0");
      assert.equal(col.hasAttribute("data-canvas-leaving-split"), true, "data-canvas-leaving-split active while animations run");

      // Even after 350ms (past old 320ms hardcoded timer), chrome stays active until WAAPI animations actually finish!
      await new Promise((r) => setTimeout(r, 360));
      assert.equal(col.hasAttribute("data-canvas-leaving-split"), true, "leaving-split stays active while WAAPI animations are still running");
      assert.equal(arrival.style.zIndex, "1", "arrival zIndex stays elevated while WAAPI animations are still running");

      // Resolve all WAAPI animations -> finish(false) fires immediately on Promise.all(animations.finished)!
      for (const a of animEvents) a.finishNow();
      await new Promise((r) => setTimeout(r, 10));
      assert.equal(col.hasAttribute("data-canvas-leaving-split"), false, "data-canvas-leaving-split clears once WAAPI animations finish");
      assert.equal(root.hasAttribute("data-canvas-animating"), false, "data-canvas-animating clears once WAAPI animations finish");
      assert.equal(arrival.style.zIndex, "", "arrival zIndex restored cleanly on finish");
    } finally {
      cleanup();
      setCanvasAnimating(false);
    }
  });
});
