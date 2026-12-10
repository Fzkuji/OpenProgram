import assert from "node:assert/strict";
import { afterEach, test } from "node:test";

import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
  },
  replace: {
    "/lib/desktop/desktop-bridge.ts": "export const desktopBridge = () => globalThis.__bridge ?? null;",
    "/lib/desktop/bridge/bridge-api.ts": "export const desktopBridge = () => globalThis.__bridge ?? null;",
  },
});

installDom();

const { createElement } = await import("react");
const { ZoomIndicator } = await import("@/components/ui/zoom-indicator");

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function installZoomBridge() {
  let listener = null;
  const steps = [];
  globalThis.__bridge = {
    isDesktop: true,
    zoom: {
      get: async () => ({ factor: 1, percent: 100 }),
      step: async (action) => {
        steps.push(action);
        return { factor: 1, percent: 100 };
      },
      onChanged: (cb) => {
        listener = cb;
        return () => {
          if (listener === cb) listener = null;
        };
      },
    },
  };
  return {
    emit(state) {
      listener?.(state);
    },
    steps,
  };
}

afterEach(() => {
  delete globalThis.__bridge;
});

test("remains hidden until zoom changes, counter-scales to constant size, and keeps Reset button at 100%", async () => {
  const bridge = installZoomBridge();
  const view = await render(createElement(ZoomIndicator, { hideDelayMs: 60 }));

  assert.equal(document.querySelector("[data-zoom-indicator]"), null);

  await view.act(async () => {
    bridge.emit({ factor: 1.5, percent: 150 });
  });

  const anchor = document.querySelector("[data-zoom-indicator-anchor]");
  const hud = document.querySelector("[data-zoom-indicator]");
  assert.ok(anchor, "anchor renders in document.body");
  assert.ok(hud, "HUD renders inside anchor");
  assert.equal(anchor.style.right, `${16 / 1.5}px`);
  assert.equal(anchor.style.bottom, `${16 / 1.5}px`);
  assert.equal(hud.style.zoom, String(1 / 1.5));
  assert.match(hud.textContent, /150%/);

  const resetBtn = hud.querySelector("button");
  assert.ok(resetBtn, "Reset button shows when percent != 100");
  assert.equal(resetBtn.disabled, false);
  assert.equal(resetBtn.textContent, "Reset");

  await view.act(async () => {
    resetBtn.click();
  });
  assert.deepEqual(bridge.steps, ["reset"]);

  await view.act(async () => {
    bridge.emit({ factor: 1, percent: 100 });
  });
  const anchorAt100 = document.querySelector("[data-zoom-indicator-anchor]");
  const hudAt100 = document.querySelector("[data-zoom-indicator]");
  assert.ok(anchorAt100);
  assert.ok(hudAt100);
  assert.equal(anchorAt100.style.right, "16px");
  assert.equal(anchorAt100.style.bottom, "16px");
  assert.equal(hudAt100.style.zoom, "1");
  assert.match(hudAt100.textContent, /100%/);
  const resetAt100 = hudAt100.querySelector("button");
  assert.ok(resetAt100, "Reset button remains rendered at 100%");
  assert.equal(resetAt100.disabled, true, "Reset button is disabled at 100%");

  await view.act(async () => {
    await wait(260);
  });
  assert.equal(document.querySelector("[data-zoom-indicator]"), null, "HUD auto-hides after delay");

  await view.unmount();
});
