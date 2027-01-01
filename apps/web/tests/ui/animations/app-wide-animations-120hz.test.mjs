import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, describe, test } from "node:test";
import { createElement as h, createRef } from "react";

import { installLoader, webRoot } from "../../_support/load.mjs";
import { installDom, render, resizeObservers, setRect } from "../../_support/dom.mjs";

installLoader({});
installDom();

const root = fileURLToPath(webRoot);
const read = (rel) => readFileSync(join(root, rel), "utf8");

function* walkSource(dir) {
  for (const entry of readdirSync(join(root, dir), { withFileTypes: true })) {
    const rel = `${dir}/${entry.name}`;
    if (entry.isDirectory()) {
      if (entry.name === "node_modules" || entry.name === ".next" || entry.name === "dist") continue;
      yield* walkSource(rel);
    } else if (/\.(?:css|tsx?)$/.test(entry.name) && !entry.name.endsWith(".d.ts")) {
      yield rel;
    }
  }
}

const stripComments = (source) => source.replace(/\/\*[\s\S]*?\*\//g, "").replace(/(^|[^:])\/\/.*$/gm, "$1");

afterEach(() => {
  document.body.innerHTML = "";
});

describe("App-wide 120Hz animation static guards", () => {
  test("zero transition-all or transition: all across apps/web source", () => {
    const offenders = [];
    for (const dir of ["app", "components", "lib"]) {
      for (const rel of walkSource(dir)) {
        const clean = stripComments(read(rel));
        if (/\btransition-all\b/.test(clean) || /transition(?:-property)?\s*:[^;]*\ball\b/.test(clean)) {
          offenders.push(rel);
        }
      }
    }
    assert.deepEqual(
      offenders,
      [],
      "Use explicit GPU/narrow transition property lists instead of transition-all / transition: all.",
    );
  });

  test("audited hot-path transitions use GPU compositor properties and containment", () => {
    const toastCss = read("components/ui/toast-host.module.css");
    assert.doesNotMatch(toastCss, /transition:\s*top\b/);
    assert.match(toastCss, /transition:\s*transform\s+var\(--motion-medium\)\s+var\(--ease-standard\)/);

    const appSection = read("components/settings/sections/application-section.tsx");
    assert.doesNotMatch(appSection, /transition-\[width\]/);
    assert.match(appSection, /transition-transform duration-200 ease-out/);

    const usageCss = read("components/settings/token-usage/usage.module.css");
    assert.doesNotMatch(usageCss, /transition:\s*width\b/);
    assert.match(usageCss, /\.barTrack\s*\{[^}]*contain:\s*layout style paint/s);
    assert.match(usageCss, /\.barFill\s*\{[^}]*transition:\s*transform var\(--motion-slow\) var\(--ease-standard\)/s);

    const contextPanel = read("components/chat/badges/context-breakdown-panel.tsx");
    assert.doesNotMatch(contextPanel, /transition-\[top,height\]/);
    assert.match(contextPanel, /transition-transform duration-150/);
    assert.match(contextPanel, /scaleY\(0\.5\)/);

    const voiceCss = read("components/chat/composer/voice/voice.module.css");
    assert.doesNotMatch(voiceCss, /transition:\s*height\b/);
    assert.match(voiceCss, /\.strip\s*\{[^}]*contain:\s*layout style/s);
    assert.match(voiceCss, /\.bar\s*\{[^}]*transition:\s*clip-path 60ms linear/s);

    const effortCss = read("app/styles/chat/composer/effort-pill.css");
    assert.doesNotMatch(effortCss, /\.effort-fill-window\s*\{[^}]*transition:\s*width\b/);
    assert.match(effortCss, /\.effort-fill-window\s*\{[^}]*transition:\s*clip-path 120ms ease-out/);

    const dagKeySheet = read("components/chat/dag/dag-key-sheet.tsx");
    assert.match(dagKeySheet, /translate3d\(8px,\s*0,\s*0\)\s*scale\(0\.95\)/);
    assert.match(dagKeySheet, /translate3d\(0,\s*0,\s*0\)\s*scale\(1\)/);

    const railCss = read("app/styles/chat/messages/message-rail.css");
    assert.match(railCss, /\.msg-rail\s*\{[^}]*contain:\s*layout style/s);

    const tabDrag = read("components/center-tabs/tab-actions/use-tab-pointer-drag.ts");
    assert.match(tabDrag, /contain:\s*"layout style"/);

    const overviewCss = read("components/center-tabs/canvas/canvas-overview.module.css");
    assert.match(overviewCss, /\.zone\s*\{[^}]*contain:\s*layout style paint/s);
  });

  test("audited hot-path icons and motion hooks share the singleton reduced-motion store", () => {
    const sharedUsers = [
      "components/solar-icons/solar-icon.tsx",
      "components/ui/fill-icon.tsx",
      "components/avatar/avatar.tsx",
      "components/avatar/bot/bot-avatar.ts",
      "components/brand-mark/brand-mark.tsx",
      "components/chat/messages/bubbles/use-action-icon-animation.ts",
      "components/chat/composer/controls/tuck-row.tsx",
      "components/chat/composer/controls/use-tuck-backdrop.ts",
      "components/chat/composer/controls/effort/effort-label.tsx",
      "components/agents/agent-overview.tsx",
      "components/agents/agents-page.tsx",
      "components/center-tabs/pages/launchpad/launchpad.tsx",
      "components/animated-icons/gauge-icon.tsx",
      "components/animated-icons/cursor-click-icon.tsx",
      "components/animated-icons/set/icons-2.tsx",
    ];
    for (const rel of sharedUsers) {
      const src = read(rel);
      assert.match(src, /from "(?:@\/|\.\.\/(?:\.\.\/)*)lib\/reduced-motion"/, `${rel} must use shared lib/reduced-motion`);
      assert.doesNotMatch(src, /\buseReducedMotion\b/, `${rel} must not allocate per-instance useReducedMotion`);
    }
  });

  test("audited observer effects declare dependency arrays to avoid per-render observer thrash", () => {
    assert.match(read("components/ui/fill-icon.tsx"), /\},\s*\[size,\s*crop\]\);/);
    assert.match(read("components/agents/agent-overview.tsx"), /mutation\?\.disconnect\(\);\s*\};\s*\},\s*\[\]\);/s);
    assert.match(read("components/chat/composer/controls/effort/effort-slider.tsx"), /useLayoutEffect\(\(\) => \{ current\.current = index; lean\(\); \}, \[index, maximum\]\);/);
    assert.match(read("components/center-tabs/strip/tab-items.tsx"), /\}, \[canonicalTabId\]\);/);
  });
});

describe("Shared reduced-motion singleton runtime", () => {
  test("allocates one MediaQueryList and one listener across multiple subscribers and cleans up", async () => {
    const { prefersReducedMotion, subscribeReducedMotion } = await import("../../../lib/reduced-motion.ts");
    const originalMatchMedia = window.matchMedia;
    let queryCount = 0;
    let addCount = 0;
    let removeCount = 0;
    let matches = false;
    const changeCallbacks = new Set();

    window.matchMedia = (query) => {
      queryCount += 1;
      return {
        media: query,
        get matches() { return matches; },
        addEventListener: (_type, cb) => { addCount += 1; changeCallbacks.add(cb); },
        removeEventListener: (_type, cb) => { removeCount += 1; changeCallbacks.delete(cb); },
      };
    };

    try {
      assert.equal(prefersReducedMotion(), false);
      assert.equal(queryCount, 1);

      let notifications = 0;
      const unsubs = Array.from({ length: 10 }, () => subscribeReducedMotion(() => { notifications += 1; }));
      assert.equal(queryCount, 1, "reuses the single cached MediaQueryList");
      assert.equal(addCount, 1, "attaches only one change listener");

      matches = true;
      for (const cb of changeCallbacks) cb();
      assert.equal(prefersReducedMotion(), true);
      assert.equal(notifications, 10);

      for (const unsub of unsubs) unsub();
      assert.equal(removeCount, 1, "detaches the shared listener once all subscribers leave");
    } finally {
      window.matchMedia = originalMatchMedia;
    }
  });
});

describe("SolarIcon static fast-path", () => {
  test("motionPreset='none' renders identical SVG without animation overhead and exposes ref handle", async () => {
    const { SolarIcon } = await import("../../../components/solar-icons/solar-icon.tsx");
    const ref = createRef();
    const view = await render(h(SolarIcon, { ref, name: "fire", size: 16, motionPreset: "none" }));
    try {
      const svg = view.container.querySelector("svg");
      assert.ok(svg);
      assert.equal(svg.getAttribute("width"), "16");
      assert.equal(svg.getAttribute("height"), "16");
      assert.equal(typeof ref.current?.startAnimation, "function");
      assert.equal(typeof ref.current?.stopAnimation, "function");
      ref.current.startAnimation();
      ref.current.stopAnimation();
    } finally {
      await view.unmount();
    }
  });
});

describe("SlidingThumb 120Hz GPU and zero-reflow drag", () => {
  test("equal-width segment slide emits transform-only WAAPI keyframes (no width/height) and preserves 420ms spring", async () => {
    const { SlidingThumb } = await import("../../../components/ui/sliding-thumb.tsx");
    const calls = [];
    function EqualGroove({ active }) {
      return h("div", { "data-groove": "" },
        h(SlidingThumb, { selector: '[data-state="on"]' }),
        h("button", { "data-state": active === 0 ? "on" : "off" }, "One"),
        h("button", { "data-state": active === 1 ? "on" : "off" }, "Two"),
      );
    }

    const view = await render(h(EqualGroove, { active: 0 }));
    try {
      const groove = view.container.querySelector("[data-groove]");
      const face = view.container.querySelector('[data-slot="sliding-thumb"]');
      const [btn0, btn1] = groove.querySelectorAll("button");

      for (const name of ["clientLeft", "clientTop"]) Object.defineProperty(groove, name, { value: 0, configurable: true });
      Object.defineProperty(groove, "clientWidth", { value: 200, configurable: true });
      Object.defineProperty(groove, "offsetWidth", { value: 200, configurable: true });
      Object.defineProperty(groove, "offsetHeight", { value: 30, configurable: true });
      setRect(groove, { left: 10, top: 5, width: 200, height: 30 });
      setRect(btn0, { left: 12, top: 7, width: 96, height: 26 });
      setRect(btn1, { left: 112, top: 7, width: 96, height: 26 });
      setRect(face, { left: 12, top: 7, width: 96, height: 26 });

      face.getAnimations = () => [];
      face.animate = (keyframes, options) => {
        calls.push({ keyframes, options });
        return { cancel() {} };
      };

      resizeObservers.trigger();
      assert.equal(face.style.transform, "translate(2px, 2px)");

      // Switch to equal-width button 1 and trigger MutationObserver path.
      await view.rerender(h(EqualGroove, { active: 1 }));
      await new Promise((resolve) => setTimeout(resolve, 0));

      assert.ok(calls.length >= 1, "triggered WAAPI slide");
      const last = calls.at(-1);
      assert.equal(last.options.duration, 420);
      assert.equal(last.keyframes.length, 4, "preserves 4-keyframe damped spring overshoot");
      for (const frame of last.keyframes) {
        assert.ok("transform" in frame, "animates transform");
        assert.equal("width" in frame, false, "equal-width slide must omit layout width");
        assert.equal("height" in frame, false, "equal-width slide must omit layout height");
      }
    } finally {
      await view.unmount();
    }
  });

  test("pointer drag follow() performs zero getBoundingClientRect reads per animation frame", async () => {
    const { SlidingThumb } = await import("../../../components/ui/sliding-thumb.tsx");
    const rafQueue = [];
    const origRaf = globalThis.requestAnimationFrame;
    const origCancelRaf = globalThis.cancelAnimationFrame;
    globalThis.requestAnimationFrame = (cb) => {
      rafQueue.push(cb);
      return rafQueue.length;
    };
    globalThis.cancelAnimationFrame = () => {};

    const view = await render(h("div", { "data-groove": "" },
      h(SlidingThumb, { selector: '[data-state="on"]' }),
      h("button", { "data-state": "on" }, "One"),
      h("button", { "data-state": "off" }, "Two"),
    ));
    const proto = window.HTMLElement.prototype;
    const realRect = proto.getBoundingClientRect;
    let rectReads = 0;

    try {
      const groove = view.container.querySelector("[data-groove]");
      const face = view.container.querySelector('[data-slot="sliding-thumb"]');
      const [btn0, btn1] = groove.querySelectorAll("button");

      for (const name of ["clientLeft", "clientTop"]) Object.defineProperty(groove, name, { value: 0, configurable: true });
      Object.defineProperty(groove, "clientWidth", { value: 200, configurable: true });
      Object.defineProperty(groove, "offsetWidth", { value: 200, configurable: true });
      Object.defineProperty(groove, "offsetHeight", { value: 30, configurable: true });
      setRect(groove, { left: 10, top: 5, width: 200, height: 30 });
      setRect(btn0, { left: 12, top: 7, width: 96, height: 26 });
      setRect(btn1, { left: 112, top: 7, width: 96, height: 26 });
      setRect(face, { left: 12, top: 7, width: 96, height: 26 });
      face.getAnimations = () => [];
      resizeObservers.trigger();

      const down = new window.Event("pointerdown", { bubbles: true, cancelable: true });
      Object.defineProperties(down, {
        button: { value: 0 },
        isPrimary: { value: true },
        pointerId: { value: 1 },
        clientX: { value: 50 },
      });
      btn0.dispatchEvent(down);
      assert.ok(rafQueue.length >= 1, "started drag rAF loop");

      proto.getBoundingClientRect = function () {
        rectReads += 1;
        return realRect.call(this);
      };

      for (let i = 0; i < 5; i += 1) {
        const move = new window.Event("pointermove", { bubbles: true });
        Object.defineProperties(move, { pointerId: { value: 1 }, clientX: { value: 60 + i * 20 } });
        groove.dispatchEvent(move);
        const cb = rafQueue.shift();
        cb?.(performance.now());
      }
      assert.equal(rectReads, 0, "drag follow() frames perform zero forced layout reads");

      const cancel = new window.Event("pointercancel", { bubbles: true });
      Object.defineProperty(cancel, "pointerId", { value: 1 });
      groove.dispatchEvent(cancel);
    } finally {
      proto.getBoundingClientRect = realRect;
      globalThis.requestAnimationFrame = origRaf;
      globalThis.cancelAnimationFrame = origCancelRaf;
      await view.unmount();
    }
  });
});

describe("MessageRail zero-reflow pointer hover sweep", () => {
  test("caches tick midpoints across repeated mousemove events", async () => {
    const { MessageRail } = await import("../../../components/chat/messages/navigation/message-rail.tsx");
    const { useSessionStore } = await import("../../../lib/session-store/index.ts");
    const seeded = {};
    const order = [];
    for (const id of ["u1", "u2", "u3", "u4"]) {
      seeded[id] = { id, role: "user", content: `q ${id}` };
      seeded[`${id}_a`] = { id: `${id}_a`, role: "assistant", content: `a ${id}`, status: "done" };
      order.push(id, `${id}_a`);
    }
    useSessionStore.setState({ currentSessionId: "s-rail-perf", rowsByView: { "s-rail-perf": seeded }, messageOrder: { "s-rail-perf": order } });

    const view = await render(h(MessageRail, { sessionId: "s-rail-perf" }));
    const proto = window.HTMLElement.prototype;
    const realRect = proto.getBoundingClientRect;
    let rectReads = 0;

    try {
      const rail = view.container.querySelector(".msg-rail");
      const anchor = view.container.querySelector(".msg-rail-anchor");
      const ticks = [...view.container.querySelectorAll(".msg-rail-dash")];
      assert.equal(ticks.length, 4);
      setRect(anchor, { left: 0, top: 200, width: 60, height: 0 });
      setRect(rail, { left: 4, top: 160, right: 64, width: 60, height: 80 });
      ticks.forEach((tick, i) => setRect(tick, { left: 16, top: 170 + i * 14, width: 9, height: 2.5 }));

      // First mousemove warms the hover geometry cache.
      await view.act(() => {
        const move = new window.Event("mousemove", { bubbles: true });
        Object.defineProperty(move, "clientY", { value: 171 });
        rail.dispatchEvent(move);
      });
      assert.equal(ticks[0].classList.contains("hovered"), true);

      proto.getBoundingClientRect = function () {
        rectReads += 1;
        return realRect.call(this);
      };

      // Subsequent mousemove sweeps across ticks read zero rects.
      await view.act(() => {
        const move = new window.Event("mousemove", { bubbles: true });
        Object.defineProperty(move, "clientY", { value: 199 });
        rail.dispatchEvent(move);
      });
      assert.equal(ticks[2].classList.contains("hovered"), true);
      assert.equal(rectReads, 0, "hover sweep reuses cached midpoints with zero layout reads");
    } finally {
      proto.getBoundingClientRect = realRect;
      await view.unmount();
    }
  });
});

describe("SectionSlide forced-reflow batching", () => {
  test("normal section switch performs zero forced offsetWidth reads", async () => {
    const { SectionSlide } = await import("../../../components/ui/section-slide.tsx");
    let offsetWidthReads = 0;
    const origDesc = Object.getOwnPropertyDescriptor(window.HTMLElement.prototype, "offsetWidth");
    Object.defineProperty(window.HTMLElement.prototype, "offsetWidth", {
      configurable: true,
      get() {
        offsetWidthReads += 1;
        return 100;
      },
    });
    try {
      const view = await render(h(SectionSlide, { memory: "anim-guard-sec", index: 0 }, "A"));
      await view.rerender(h(SectionSlide, { memory: "anim-guard-sec", index: 1 }, "B"));
      assert.equal(offsetWidthReads, 0, "fresh entrance does not force layout via offsetWidth");
      const box = view.container.querySelector('[data-slot="section-slide"]');
      assert.equal(box.dataset.sectionEnter, "forward");
      await view.unmount();
    } finally {
      if (origDesc) Object.defineProperty(window.HTMLElement.prototype, "offsetWidth", origDesc);
      else delete window.HTMLElement.prototype.offsetWidth;
    }
  });
});

describe("VoiceStrip GPU clip-path waveform", () => {
  test("renders speaking bars using clipPath instead of inline height", async () => {
    const { VoiceStrip } = await import("../../../components/chat/composer/voice/voice-controls.tsx");
    const view = await render(h(VoiceStrip, {
      state: "recording",
      levels: [
        { speaking: false, level: 0 },
        { speaking: true, level: 0.5 },
        { speaking: true, level: 1 },
      ],
    }));
    try {
      const items = [...view.container.querySelectorAll("i")];
      assert.equal(items.length, 3);
      assert.equal(items[1].style.height, "", "bar does not mutate layout height");
      assert.match(items[1].style.clipPath, /^inset\([\d.]+px 0 round var\(--radius-2xs\)\)$/);
      assert.equal(items[2].style.clipPath, "inset(0.00px 0 round var(--radius-2xs))");
    } finally {
      await view.unmount();
    }
  });
});
