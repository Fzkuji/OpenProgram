// Regression tests for Wave 4 Track C-B (Chat Transcript Resize Settle, Containment & Zero :has()):
// 1. Passive window resize signal activates Frame-0 data-width-settling and gates written-parts / KeepPlace / RecyclableRow
// 2. measurePartsAgain() keeps data-written (content-visibility: auto) intact and re-observes in small idle batches
// 3. KeepPlace skips equal drawn Sets and motion/settling states (0 forced layout reads on split mount)
// 4. mermaid.ts caches themeVariables per theme attributes (0 repeat probe/getComputedStyle) & drops style/class observation
// 5. bubbles.css removes all 4 runtime :has() selectors via static classes (.md-p-code, .md-task-item, .md-task-checked, .bot-bubble-wide)
// 6. Safe contain: layout style on .message.assistant & .chat-stream-body while keeping .msg-slot fixed-editor safe
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { afterEach, test } from "node:test";
import { fileURLToPath } from "node:url";
import { installLoader, STUBS } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

const web = dirname(fileURLToPath(new URL("../../../package.json", import.meta.url)));

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/lib/clipboard": "export const copyText = async () => true;",
    mermaid: `export default {
      initialize(cfg) { globalThis.__w4MermaidInit = (globalThis.__w4MermaidInit || 0) + 1; globalThis.__w4MermaidCfg = cfg; },
      async parse(source) { return source.trim().startsWith("graph"); },
      async render(id) { return { svg: "<svg data-id='" + id + "'></svg>" }; },
    };`,
  },
});

installDom();
if (typeof document.getSelection !== "function") {
  document.getSelection = () => null;
}

// Track ResizeObserver instances so we can drive written-parts / viewport deterministically.
const resizeObservers = [];
const OrigRO = globalThis.ResizeObserver;
globalThis.ResizeObserver = class MockRO {
  constructor(cb) {
    this.cb = cb;
    this.targets = new Set();
    this.observeCalls = 0;
    this.unobserveCalls = 0;
    resizeObservers.push(this);
  }
  observe(el) { this.targets.add(el); this.observeCalls += 1; }
  unobserve(el) { this.targets.delete(el); this.unobserveCalls += 1; }
  disconnect() { this.targets.clear(); }
  fire(entries) { this.cb(entries, this); }
};
window.ResizeObserver = globalThis.ResizeObserver;

const { createElement: h } = await import("react");
const {
  windowResizing: isWindowResizing,
  onViewportMotionChange: onWindowResizeMotion,
  resetWindowResizeStateForTests,
} = await import("../../../lib/tabs/canvas/rail-motion.ts");
const { partWritten, partOpen, measurePartsAgain } = await import("../../../lib/chat/markdown/written-parts.ts");
const { KeepPlace } = await import("../../../components/chat/messages/list/keep-place.tsx");
const { placeAnchor, holdViewBelow } = await import("../../../lib/chat/history/history-viewport.ts");
const { useMessageViewport, WIDTH_SETTLING_ATTR } = await import("../../../components/chat/messages/list/use-message-viewport.ts");
const { setCanvasAnimating } = await import("../../../lib/tabs/canvas/canvas-motion.ts");
const { renderMd } = await import("../../../lib/runtime-bridge/dom/markdown-render.ts");
const { renderMermaidIn } = await import("../../../lib/chat/markdown/mermaid.ts");

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

afterEach(() => {
  resetWindowResizeStateForTests();
  setCanvasAnimating(false);
  document.body.innerHTML = "";
});

test("window resize activates Frame-0 data-width-settling and repaint() skips full-column will-change on normal transcripts", async () => {
  const area = document.createElement("div");
  area.id = "chatArea";
  area.className = "chat-area";
  Object.defineProperty(area, "clientWidth", { configurable: true, get: () => 900 });
  Object.defineProperty(area, "clientHeight", { configurable: true, get: () => 700 });
  Object.defineProperty(area, "scrollHeight", { configurable: true, get: () => 2400 });
  const list = document.createElement("div");
  list.id = "chatMessages";
  list.className = "chat-messages";
  Object.defineProperty(list, "scrollHeight", { configurable: true, get: () => 2400 });
  area.append(list);
  document.body.append(area);

  function Harness() {
    useMessageViewport("chat-1", [{ kind: "row", id: "r1" }], true);
    return null;
  }

  const view = await render(h(Harness));
  assert.equal(area.hasAttribute(WIDTH_SETTLING_ATTR), false);
  assert.equal(isWindowResizing(), false);

  // Frame 0 of window resize sets data-width-settling synchronously BEFORE any RO tick!
  window.dispatchEvent(new window.Event("resize"));
  assert.equal(isWindowResizing(), true);
  assert.equal(area.hasAttribute(WIDTH_SETTLING_ATTR), true, "data-width-settling must activate on Frame 0 of window resize");

  // Wait for window resize settle (140ms) + widthSettle (120ms) -> clears settling cleanly.
  await view.act(() => wait(310));
  assert.equal(isWindowResizing(), false);
  assert.equal(area.hasAttribute(WIDTH_SETTLING_ATTR), false);
  assert.equal(list.style.willChange, "", "normal-height transcript must not allocate full-column will-change: transform");

  // Tall text block (>4000px) promoted during repaint() must clear will-change on unmount even before 2 rAFs elapse.
  let areaWidth = 900;
  Object.defineProperty(area, "clientWidth", { configurable: true, get: () => areaWidth });
  Object.defineProperty(list, "scrollHeight", { configurable: true, get: () => 5200 });
  const tall = document.createElement("div");
  tall.className = "chat-text";
  Object.defineProperty(tall, "offsetHeight", { configurable: true, get: () => 4600 });
  list.append(tall);
  areaWidth = 760;
  const vpRo = resizeObservers.find((o) => o.targets.has(area));
  assert.ok(vpRo, "viewport ResizeObserver tracks area");
  const origRaf = globalThis.requestAnimationFrame;
  const origCancelRaf = globalThis.cancelAnimationFrame;
  const pendingRafs = new Map();
  let nextRafId = 1;
  globalThis.requestAnimationFrame = (cb) => {
    const id = nextRafId++;
    pendingRafs.set(id, cb);
    return id;
  };
  globalThis.cancelAnimationFrame = (id) => { pendingRafs.delete(id); };
  try {
    await view.act(() => {
      vpRo.fire([{ target: area, contentRect: { width: 760, height: 700 } }]);
    });
    await view.act(() => wait(140));
    // Repaint defers past paint via afterNextPaint so Phase 1 never unlocks off-screen content-visibility slots.
    assert.equal(tall.style.willChange, "", "tall-block repaint scan waits until after paint");
    await view.act(async () => {
      const queued = [...pendingRafs.values()];
      pendingRafs.clear();
      for (const cb of queued) cb(performance.now());
      await wait(10);
    });
    assert.equal(tall.style.willChange, "transform", "tall block (>4000px) gets temporary will-change promotion post-paint");
    await view.unmount();
    assert.equal(tall.style.willChange, "", "unmounting mid-repaint must clear promoted tall-block will-change");
    assert.equal(pendingRafs.size, 0, "unmounting cancels pending repaint rAF");
  } finally {
    globalThis.requestAnimationFrame = origRaf;
    globalThis.cancelAnimationFrame = origCancelRaf;
  }
});

test("measurePartsAgain preserves data-written (content-visibility: auto) and drains re-observation in small batches", async () => {
  const root = document.createElement("div");
  const parts = Array.from({ length: 10 }, () => {
    const el = document.createElement("span");
    el.className = "md-rendered";
    el.setAttribute("data-written", "");
    el.style.setProperty("contain-intrinsic-height", "240px");
    root.append(el);
    return el;
  });
  document.body.append(root);

  const writtenRo = resizeObservers[0];
  assert.ok(writtenRo, "written-parts ResizeObserver registered");

  // Window resize defers written-parts updates cleanly without stripping data-written.
  const freshPart = document.createElement("span");
  freshPart.className = "md-rendered";
  root.append(freshPart);
  partWritten(freshPart);
  window.dispatchEvent(new window.Event("resize"));
  writtenRo.fire([{ target: freshPart, contentRect: { height: 180 } }]);
  assert.equal(freshPart.hasAttribute("data-written"), false, "written-parts defers writes while windowResizing()");
  resetWindowResizeStateForTests();

  const beforeUnobs = writtenRo.unobserveCalls;
  measurePartsAgain(root);
  // Immediately after calling measurePartsAgain, EVERY part keeps data-written!
  for (const el of parts) {
    assert.equal(el.hasAttribute("data-written"), true, "measurePartsAgain must NEVER strip data-written");
  }
  await wait(80);
  // Still keeps data-written on every part after idle drain finishes, while re-observing cleanly!
  for (const el of parts) {
    assert.equal(el.hasAttribute("data-written"), true);
    partOpen(el);
  }
  partOpen(freshPart);
  assert.ok(writtenRo.unobserveCalls > beforeUnobs, "written parts re-observed cleanly across batches");
});

test("KeepPlace skips equal drawn Sets and skips motion/settling without forced layout reads", async () => {
  const area = document.createElement("div");
  area.className = "chat-area";
  let rectReads = 0;
  let scrollTopVal = 400;
  Object.defineProperty(area, "clientHeight", { configurable: true, get: () => 600 });
  Object.defineProperty(area, "scrollHeight", { configurable: true, get: () => 2000 });
  Object.defineProperty(area, "scrollTop", {
    configurable: true,
    get: () => scrollTopVal,
    set: (v) => { scrollTopVal = v; },
  });
  area.getBoundingClientRect = () => { rectReads += 1; return { top: 0, bottom: 600, height: 600 }; };

  const row = document.createElement("div");
  row.dataset.msgSlot = "m1";
  let rowTop = 100;
  row.getBoundingClientRect = () => { rectReads += 1; return { top: rowTop, bottom: rowTop + 120, height: 120 }; };
  area.append(row);
  document.body.append(area);

  const areaRef = { current: area };
  const view = await render(h(KeepPlace, { drawn: new Set(["m1", "m2"]), areaRef }));
  assert.equal(rectReads, 0);

  // 1. New Set with exact same IDs -> shouldComponentUpdate returns false -> 0 rect reads!
  await view.rerender(h(KeepPlace, { drawn: new Set(["m1", "m2"]), areaRef }));
  assert.equal(rectReads, 0, "equal drawn Set must not read layout");

  // 2. Changed Set while canvasPanesMoving() -> 0 rect reads!
  setCanvasAnimating(true);
  await view.rerender(h(KeepPlace, { drawn: new Set(["m1", "m2", "m3"]), areaRef }));
  assert.equal(rectReads, 0, "KeepPlace must skip layout reads while canvasPanesMoving()");
  setCanvasAnimating(false);

  // 3. Changed Set while data-width-settling -> 0 rect reads!
  area.setAttribute(WIDTH_SETTLING_ATTR, "");
  await view.rerender(h(KeepPlace, { drawn: new Set(["m1", "m2", "m3", "m4"]), areaRef }));
  assert.equal(rectReads, 0, "KeepPlace must skip layout reads under data-width-settling");
  // Also verify holdViewBelow skips under data-width-settling.
  holdViewBelow(row, 40);
  assert.equal(rectReads, 0, "holdViewBelow must skip under data-width-settling");
  area.removeAttribute(WIDTH_SETTLING_ATTR);

  // 4. At rest with changed Set -> captures & restores anchor accurately!
  rowTop = 135;
  assert.equal(placeAnchor(area, { id: "m1", offset: 100 }), true);
  assert.equal(scrollTopVal, 435);

  await view.unmount();
});

test("mermaid.ts caches themeVariables per theme attributes (0 repeat style reads) and marks .bot-bubble-wide", async () => {
  let gcsCalls = 0;
  const origGCS = globalThis.getComputedStyle;
  globalThis.getComputedStyle = () => {
    gcsCalls += 1;
    return { color: "", colorScheme: "light", fontFamily: "Inter" };
  };
  document.documentElement.setAttribute("data-theme", "default");
  document.documentElement.setAttribute("data-theme-mode", "light");
  try {
    const bubble = document.createElement("div");
    bubble.className = "bot-bubble";
    bubble.innerHTML = `<div class="md-code"><div class="md-code-head"><span class="md-code-lang">mermaid</span><button type="button" class="md-code-copy"></button></div><pre><code class="language-mermaid">graph TD; A--&gt;B</code></pre></div>`;
    document.body.append(bubble);
    renderMermaidIn(bubble);
    await wait(25);
    assert.equal(bubble.classList.contains("bot-bubble-wide"), true, "mermaid card marks enclosing .bot-bubble-wide");
    const afterFirst = gcsCalls;
    assert.ok(afterFirst > 0, "initial theme measurement populates cache");

    // Second diagram in same theme (e.g. split pane mount) hits cache with ZERO getComputedStyle calls!
    const bubble2 = document.createElement("div");
    bubble2.className = "bot-bubble";
    bubble2.innerHTML = `<div class="md-code"><div class="md-code-head"><span class="md-code-lang">mermaid</span><button type="button" class="md-code-copy"></button></div><pre><code class="language-mermaid">graph LR; C--&gt;D</code></pre></div>`;
    document.body.append(bubble2);
    renderMermaidIn(bubble2);
    await wait(25);
    assert.equal(gcsCalls, afterFirst, "repeat mermaid mount in unchanged theme must perform ZERO getComputedStyle calls");
    assert.equal(bubble2.classList.contains("bot-bubble-wide"), true);
  } finally {
    document.body.innerHTML = "";
    document.documentElement.removeAttribute("data-theme");
    document.documentElement.removeAttribute("data-theme-mode");
    await wait(5);
    globalThis.getComputedStyle = origGCS;
  }
});

test("bubbles.css eliminates all runtime :has() selectors via static markdown classes and isolates assistant layout containment", () => {
  const bubbles = readFileSync(join(web, "app/styles/chat/messages/bubbles.css"), "utf8");
  const streamBlocks = readFileSync(join(web, "app/styles/chat/messages/stream-blocks.css"), "utf8");
  const transcript = readFileSync(join(web, "app/styles/chat/pane/transcript.css"), "utf8");
  const mermaidSrc = readFileSync(join(web, "lib/chat/markdown/mermaid.ts"), "utf8");
  const visualFramesSrc = readFileSync(join(web, "lib/chat/markdown/visual-frames.ts"), "utf8");

  assert.doesNotMatch(bubbles, /:has\(/, "bubbles.css must have zero runtime :has() selectors");
  assert.match(bubbles, /\.chat-stream-body > \.chat-text > \.md-rendered > p\.md-p-code\b/);
  assert.match(bubbles, /\.message-content li\.md-task-item\b/);
  assert.match(bubbles, /\.message-content li\.md-task-checked\b/);
  assert.match(bubbles, /\.bot-bubble\.bot-bubble-wide\b/);
  assert.match(bubbles, /\.message\.assistant\s*\{[^}]*contain:\s*layout style;/s);
  assert.match(streamBlocks, /\.chat-stream-body\s*\{[^}]*contain:\s*layout style;/s);
  assert.match(transcript, /\.msg-slot\s*\{[^}]*contain:\s*style;/s, ".msg-slot keeps contain: style so user inline editor position:fixed is unaffected");
  assert.doesNotMatch(mermaidSrc, /attributeFilter:\s*\[[^\]]*["'](?:style|class)["']/, "mermaid theme observer must not watch generic style/class mutations on html");
  assert.match(mermaidSrc, /data-theme-style/, "mermaid theme observer watches data-theme-style");
  assert.match(visualFramesSrc, /data-theme-style/, "visual-frames theme observer watches data-theme-style");

  // Verify static class stamping on rendered markdown HTML.
  const html = renderMd("Plain paragraph.\n\nParagraph with `inline()` code.\n\n- [ ] Todo item\n- [x] Done item\n- Normal bullet");
  const host = document.createElement("div");
  host.innerHTML = html;
  const paragraphs = Array.from(host.querySelectorAll("p"));
  assert.equal(paragraphs[0].classList.contains("md-p-code"), false);
  assert.equal(paragraphs[1].classList.contains("md-p-code"), true);
  const items = Array.from(host.querySelectorAll("li"));
  assert.equal(items[0].classList.contains("md-task-item"), true);
  assert.equal(items[0].classList.contains("md-task-checked"), false);
  assert.equal(items[1].classList.contains("md-task-item"), true);
  assert.equal(items[1].classList.contains("md-task-checked"), true);
  assert.equal(items[2].classList.contains("md-task-item"), false);
});
