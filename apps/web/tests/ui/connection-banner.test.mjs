import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { afterEach, test } from "node:test";

import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render, resizeObservers, setRect } from "../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
  },
});

installDom({
  html: '<!doctype html><html><head></head><body><div class="center-col"></div><div id="root"></div></body></html>',
});

Object.defineProperty(document.documentElement, "clientWidth", {
  value: 1200,
  configurable: true,
});

const { createElement } = await import("react");
const { ConnectionBanner } = await import("@/components/ui/connection-banner");

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

const emitConnection = (connected) => {
  window.dispatchEvent(new window.CustomEvent("op:browser-connection", { detail: { connected } }));
};

afterEach(() => {
  document.documentElement.removeAttribute("data-canvas-fullscreen");
  const col = document.querySelector(".center-col");
  if (col) setRect(col, { left: 0, width: 0, height: 0 });
});

test("hidden on initial mount and stays hidden when reconnected before graceMs", async () => {
  const view = await render(createElement(ConnectionBanner, { graceMs: 30 }));
  assert.equal(document.querySelector("[data-connection-banner]"), null);

  await view.act(async () => {
    emitConnection(false);
    await wait(10);
    emitConnection(true);
    await wait(40);
  });

  assert.equal(document.querySelector("[data-connection-banner]"), null);
  await view.unmount();
});

test("portals into document.body after graceMs, retries on click, and hides on reconnect", async () => {
  const view = await render(createElement(ConnectionBanner, { graceMs: 20 }));

  let reconnectClicks = 0;
  const onReconnect = () => {
    reconnectClicks += 1;
  };
  window.addEventListener("op:ws-reconnect-now", onReconnect);

  try {
    await view.act(async () => {
      emitConnection(false);
      await wait(45);
    });

    const banner = document.querySelector("[data-connection-banner]");
    assert.ok(banner, "banner renders after grace window");
    assert.equal(banner.parentElement?.parentElement, document.body, "portals host into document.body");
    assert.match(banner.textContent, /Disconnected from Worker/);

    const retryBtn = banner.querySelector("button");
    assert.ok(retryBtn, "Retry button renders");
    await view.act(async () => {
      retryBtn.click();
    });
    assert.equal(reconnectClicks, 1);

    await view.act(async () => {
      emitConnection(true);
    });
    assert.equal(document.querySelector("[data-connection-banner]"), null, "banner hides immediately on reconnect");
  } finally {
    window.removeEventListener("op:ws-reconnect-now", onReconnect);
    await view.unmount();
  }
});

test("centers horizontally over the visible .center-col and updates on resize", async () => {
  const col = document.querySelector(".center-col");
  setRect(col, { left: 260, top: 40, width: 680, height: 700 });

  const view = await render(createElement(ConnectionBanner, { graceMs: 20 }));

  await view.act(async () => {
    emitConnection(false);
    await wait(45);
  });

  const banner = document.querySelector("[data-connection-banner]");
  const host = banner?.parentElement;
  assert.ok(host, "host renders");
  assert.equal(host.style.left, `${260 + 680 / 2}px`);

  await view.act(async () => {
    setRect(col, { left: 100, top: 40, width: 800, height: 700 });
    resizeObservers.trigger(col);
  });
  assert.equal(host.style.left, `${100 + 800 / 2}px`);

  await view.unmount();
});

test("CSS positions banner below tab strip with opaque popover surface and toast z-index", () => {
  const css = readFileSync(
    new URL("../../components/ui/connection-banner.module.css", import.meta.url),
    "utf8",
  );
  assert.match(css, /top:\s*calc\(env\(safe-area-inset-top,\s*0px\)\s*\+\s*56px\)/);
  assert.match(css, /z-index:\s*var\(--z-toast\)/);
  assert.match(css, /background:\s*var\(--surface-popover\)/);
  assert.doesNotMatch(css, /--bg-surface(?![\w-])|--surface(?![\w-])/);
});
