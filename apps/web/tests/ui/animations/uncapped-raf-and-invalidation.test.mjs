// Regression guards for Wave 3 uncapped high-refresh rendering & style-invalidation fixes:
// 1. Tailwind v4 `group-hover:*` / `group-focus-*` / `group-active:*` / `group-data-*`
//    rules are hoisted by postcss-has-ancestor.cjs so Blink keeps narrow class
//    invalidation sets instead of whole-subtree invalidations on hover/toggle.
// 2. phone-app.css contains zero `[class*=...]` attribute-substring selectors
//    that poison Blink's global `[class]` invalidation set on `#sidebar.collapsed`.
// 3. sidebar.module.css changes zero inherited properties (`pointer-events`,
//    `visibility`, etc.) on Frame 0 `.collapsed` (moved to `[data-rail-closed]`).
// 4. tabIsFree() short-circuits O(1) for focused fields/layers with 0 full-DOM
//    querySelectorAll scans.
// 5. useTuckedControls() gates canvasPanesMoving() alongside railsMoving() and
//    re-arms ResizeObserver post-layout on settle instead of forcing offsetLeft.
// 6. Zero artificial 30/60 FPS caps or frame-rate-dependent canvas loops in
//    agents-page.module.css, inspect-sub-agent.ts, welcome code-rain canvases,
//    frame-clock.ts, and use-ws.ts.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, test } from "node:test";
import postcss from "postcss";
import tailwind from "@tailwindcss/postcss";
import { JSDOM } from "jsdom";

import hasAncestor from "../../../scripts/postcss-has-ancestor.cjs";
import { installLoader, webRoot } from "../../_support/load.mjs";
import { installDom, render, resizeObservers } from "../../_support/dom.mjs";

installLoader({});
const window = installDom();
const { createElement: h, useRef } = await import("react");

const root = fileURLToPath(webRoot);
const read = (rel) => readFileSync(join(root, rel), "utf8");
const stripComments = (source) => source.replace(/\/\*[\s\S]*?\*\//g, "");

const INHERITED = /^(--|visibility$|pointer-events$|interactivity$|color$|cursor$|font|line-height$|letter-spacing$|word-spacing$|white-space|text-(align|indent|transform|shadow|rendering|wrap)|direction$|writing-mode$|quotes$|list-style|tab-size$|hyphens$|caret-color$|color-scheme$|accent-color$|user-select$|-webkit-text)/;

describe("Wave 3 Blink invalidation & Frame-0 style-recalc guards", () => {
  test("compiled globals.css has zero unhoisted Tailwind group-hover/focus/active/data :is(... *) rules", async () => {
    const from = join(root, "app/globals.css");
    const { css } = await postcss([tailwind({ optimize: false }), hasAncestor()]).process(readFileSync(from, "utf8"), { from });
    const parsed = postcss.parse(css);
    const badInteractive = [];
    const badSingleGroup = [];
    parsed.walkRules((rule) => {
      for (const selector of rule.selectors ?? []) {
        if (/:is\(:where\(\.group[^)]*\):(?:hover|focus|focus-visible|focus-within|active)\s+\*\)/.test(selector)) {
          badInteractive.push(selector);
        }
        // Any selector with a single `:is(:where(.group...)... *)` and no leading ancestor must be hoisted.
        if (/^\.[^ ]+:is\(:where\(\.group[^)]*\)[^()]* \*\)/.test(selector)) {
          badSingleGroup.push(selector);
        }
      }
    });
    assert.deepEqual(badInteractive, [], "group-hover/focus/active must hoist :where(.group) to avoid Blink global subtree invalidation");
    assert.deepEqual(badSingleGroup, [], "single-modifier Tailwind group-* rules must hoist :where(.group) ancestor");
    assert.match(css, /:where\(\.group\):hover \.group-hover\\:opacity-100/, "group-hover utilities stay active with exact hoisted selector");
  });

  test("phone-app.css has zero [class*=] selectors and uses stable data-* hooks", () => {
    const phoneCss = stripComments(read("app/styles/base/phone-app.css"));
    assert.doesNotMatch(phoneCss, /\[class\*=/, "phone-app.css must not use [class*=] selectors that poison Blink global [class] invalidation");
    assert.match(phoneCss, /\[data-composer-send\]\[data-composer-send-btn\]:not\(\[data-empty\]\)/);
    assert.match(phoneCss, /\[data-phone-layout\]\[data-voice\] \[role="status"\]\[data-voice-strip\]/);
    assert.match(phoneCss, /\[data-rail-part="rail"\]/);
    assert.match(phoneCss, /\[data-rail-part="label"\]/);
    assert.match(phoneCss, /\[data-rail-part="icon"\]/);
    assert.match(phoneCss, /\[data-rail-part="split"\]/);

    const secondaryRail = read("components/ui/secondary-rail.tsx");
    for (const part of ["split", "rail", "label", "icon"]) {
      assert.match(secondaryRail, new RegExp(`data-rail-part="${part}"`));
    }
    assert.match(read("components/chat/composer/index.tsx"), /data-composer-send-btn=/);
    assert.match(read("components/chat/composer/voice/voice-controls.tsx"), /data-voice-strip=""/);
  });

  test("sidebar.module.css toggles zero inherited properties on .collapsed Frame 0", () => {
    const sheet = postcss.parse(read("components/sidebar/sidebar.module.css"));
    const offenders = [];
    sheet.walkRules((rule) => {
      const keyed = (rule.selectors ?? []).filter((sel) => /\.collapsed/.test(sel) && !/data-sidebar-closed/.test(sel));
      if (!keyed.length) return;
      rule.walkDecls((decl) => {
        if (decl.parent === rule && INHERITED.test(decl.prop)) {
          offenders.push(`${keyed.join(", ")} { ${decl.prop}: ${decl.value} }`);
        }
      });
    });
    assert.deepEqual(offenders, [], "sidebar.module.css .collapsed rules must not mutate inherited properties on Frame 0");
    const css = stripComments(read("components/sidebar/sidebar.module.css"));
    assert.match(css, /:global\(\.sidebar\[data-rail-closed\]\) \.railSummary \{ pointer-events: auto; \}/);
    assert.match(css, /:global\(\.sidebar\[data-rail-closed\]\) \.programMenu \{ visibility: hidden; \}/);
  });

  test("UserMenuFooter and PrimaryNavLinks are memoized so Tab sidebar toggle avoids redundant reconciliations", () => {
    assert.match(read("components/user-menu-footer.tsx"), /export const UserMenuFooter = memo\(/);
    assert.match(read("components/sidebar/sidebar-primary-nav.tsx"), /const PrimaryNavLinks = memo\(/);
  });

  test("tabIsFree returns false in O(1) for focused fields and menus with 0 document.querySelectorAll scans", async () => {
    const { tabIsFree } = await import("../../../lib/keybindings/tab-key.ts");
    const dom = new JSDOM(`<body><input id="field"><div role="menu"><button id="item">Item</button></div></body>`);
    const doc = dom.window.document;
    let qsaCalls = 0;
    const origQsa = doc.querySelectorAll.bind(doc);
    doc.querySelectorAll = (...args) => {
      qsaCalls += 1;
      return origQsa(...args);
    };

    doc.getElementById("field").focus();
    assert.equal(tabIsFree(doc), false);
    assert.equal(qsaCalls, 0, "focused <input> must short-circuit without full-document querySelectorAll");

    doc.getElementById("item").focus();
    assert.equal(tabIsFree(doc), false);
    assert.equal(qsaCalls, 0, "focused menu item must short-circuit without full-document querySelectorAll");
  });

  test("useTuckedControls gates canvasPanesMoving() and re-observes box on settle instead of forcing bare offsetLeft", async () => {
    const { setCanvasAnimating } = await import("../../../lib/tabs/canvas/canvas-motion.ts");
    const { useTuckedControls } = await import("../../../components/chat/composer/controls/use-tucked-controls.ts");
    let boxEl;
    let bandEl;
    const boxLayout = { left: 20, top: 0, width: 500, height: 48 };
    const origDescriptors = {};
    for (const [prop, key] of [["offsetLeft", "left"], ["offsetTop", "top"], ["offsetWidth", "width"], ["offsetHeight", "height"]]) {
      origDescriptors[prop] = Object.getOwnPropertyDescriptor(window.HTMLElement.prototype, prop);
      Object.defineProperty(window.HTMLElement.prototype, prop, {
        configurable: true,
        get() { return this.hasAttribute("data-w3-tuck-box") ? boxLayout[key] : 0; },
      });
    }

    function Host() {
      const boxRef = useRef(null);
      const tuck = useTuckedControls(boxRef, true);
      return h(
        "div",
        { className: "stack" },
        h("div", { ref: (el) => { tuck.bandRef.current = el; bandEl = el; }, "data-tuck-band": "" }),
        h("div", { ref: (el) => { boxRef.current = el; boxEl = el; }, "data-w3-tuck-box": "" }),
      );
    }

    const view = await render(h(Host));
    try {
      let bandWrites = 0;
      const rawStyle = bandEl.style;
      Object.defineProperty(bandEl, "style", {
        configurable: true,
        value: new Proxy(rawStyle, {
          get: (t, k) => t[k],
          set: (t, k, v) => { bandWrites += 1; t[k] = v; return true; },
        }),
      });

      setCanvasAnimating(true);
      boxLayout.left = 60;
      resizeObservers.trigger(boxEl);
      assert.equal(bandWrites, 0, "useTuckedControls skips writes while canvasPanesMoving()");

      setCanvasAnimating(false);
      // Simulate real-browser post-layout ResizeObserver delivery on re-observe.
      resizeObservers.trigger(boxEl);
      assert.equal(bandEl.style.left, "54px", "re-observed ResizeObserver places band cleanly on settle");
      const writesAfterRo = bandWrites;
      await view.act(async () => { await new Promise((resolve) => setTimeout(resolve, 25)); });
      assert.equal(bandWrites, writesAfterRo, "fallback timer is a no-op once post-layout ResizeObserver delivered");
    } finally {
      setCanvasAnimating(false);
      for (const [prop, desc] of Object.entries(origDescriptors)) {
        if (desc) Object.defineProperty(window.HTMLElement.prototype, prop, desc);
        else delete window.HTMLElement.prototype[prop];
      }
      await view.unmount();
    }
  });
});

describe("Wave 3 uncapped high-refresh & delta-time invariance guards", () => {
  test("agents-page.module.css uses continuous GPU linear sheen drift instead of 30fps steps()", () => {
    const css = stripComments(read("components/agents/agents-page.module.css"));
    assert.doesNotMatch(css, /steps\(1680\)|steps\(2160\)/, "remove 30fps step quantization from GPU sheen");
    assert.match(css, /animation:agentSheen0 56s linear infinite/);
    assert.match(css, /animation:agentSheen1 72s linear infinite/);
  });

  test("inspect-sub-agent.ts uses native requestAnimationFrame and a wall-clock budget instead of 16ms setTimeout", () => {
    const src = stripComments(read("components/chat/composer/inspect-sub-agent.ts"));
    assert.doesNotMatch(src, /setTimeout\s*\(\s*resolve\s*,\s*16\s*\)/);
    assert.match(src, /requestAnimationFrame\(/);
    assert.match(src, /performance\.now\(\) - started >= 256/);
  });

  test("welcome code-rain canvas loops are delta-time and wall-clock invariant across 60/120/240/360Hz+", async () => {
    const { swapChance } = await import("../../../lib/chat/code-rain.ts");
    assert.ok(Math.abs(swapChance(0.04, 1 / 60) - 0.04) < 1e-12);
    // 4 frames at 240 Hz match 1 frame at 60 Hz cumulative survival probability.
    const p240 = swapChance(0.04, 1 / 240);
    assert.ok(Math.abs((1 - p240) ** 4 - (1 - 0.04)) < 1e-12);

    const styleSrc = stripComments(read("components/chat/welcome/code-rain-style.tsx"));
    assert.doesNotMatch(styleSrc, /Math\.random\(\)\s*<\s*0\.04\b/);
    assert.match(styleSrc, /swapChance\(0\.04,\s*dt\)/);

    const introSrc = stripComments(read("components/chat/welcome/always-on-intro.tsx"));
    assert.doesNotMatch(introSrc, /Math\.random\(\)\s*<\s*\(settled\s*\?\s*0\.02\s*:\s*0\.2\)/);
    assert.match(introSrc, /swapChance\(0\.02,\s*dt\)/);
    assert.match(introSrc, /swapChance\(0\.2,\s*dt\)/);

    const arrivalsSrc = stripComments(read("components/chat/welcome/code-rain-arrivals.tsx"));
    assert.doesNotMatch(arrivalsSrc, /Math\.random\(\)\s*<\s*0\.03\b/);
    assert.match(arrivalsSrc, /swapChance\(0\.03,\s*dt\)/);

    const backdropSrc = stripComments(read("components/chat/welcome/welcome-backdrop.tsx"));
    assert.doesNotMatch(backdropSrc, /frame\+\+\s*%\s*60/);
    assert.match(backdropSrc, /now - lastPaletteAt >= 1000/);

    const botRuntimeSrc = stripComments(read("components/avatar/bot/runtime.ts"));
    assert.match(botRuntimeSrc, /setFramesPaused\(token,\s*railsMoving\(\)\s*\|\|\s*canvasPanesMoving\(\)\)/);
  });

  test("use-ws.ts tightens burst slice budgets for 240Hz/360Hz+ high-refresh displays", () => {
    const src = stripComments(read("lib/net/ws/use-ws.ts"));
    assert.match(src, /const FRAME_BUDGET_MS = 3;/);
    assert.match(src, /t0 - sliceWindowStart >= 4/);
  });
});
