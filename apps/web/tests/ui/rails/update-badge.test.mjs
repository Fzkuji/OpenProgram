import assert from "node:assert/strict";
import { afterEach, test } from "node:test";

import { installLoader, STUBS } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/components/solar-icons": "export const SolarIcon = () => null;",
  },
  replace: { "/lib/desktop/desktop-bridge.ts": "export const desktopBridge = () => globalThis.__bridge ?? null;", "/lib/desktop/bridge/bridge-api.ts": "export const desktopBridge = () => globalThis.__bridge ?? null;" },
});
const window = installDom();
globalThis.getComputedStyle ??= window.getComputedStyle?.bind(window) ?? (() => ({ animationName: "none" }));

const { createElement } = await import("react");
const { UpdateBadge } = await import("@/components/sidebar/update-badge");

const flush = () => new Promise((resolve) => setTimeout(resolve, 0));

function installBridge(state) {
  globalThis.__bridge = {
    updates: {
      getState: async () => state,
      onState: () => () => {},
      install: async () => null,
      openRelease: async () => null,
    },
  };
}

afterEach(() => { delete globalThis.__bridge; });

test("a prepared update renders the badge as one button beside the wordmark", async () => {
  installBridge({ status: "ready", currentVersion: "1.4.0", readyVersion: "1.5.0", installsInPlace: true });
  const view = await render(createElement(UpdateBadge));
  await view.act(flush);
  const buttons = view.container.querySelectorAll("button");
  assert.equal(buttons.length, 1);
  assert.equal(buttons[0].textContent, "New");
  assert.ok(buttons[0].className.includes("uppercase"));
  assert.equal(buttons[0].getAttribute("aria-label"), "OpenProgram 1.5.0 is ready");
  await view.unmount();
});

test("nothing shows before an update is prepared or available", async () => {
  installBridge({ status: "downloading", currentVersion: "1.4.0", readyVersion: null });
  const view = await render(createElement(UpdateBadge));
  await view.act(flush);
  assert.equal(view.container.querySelector("button"), null);
  await view.unmount();
});

test("while downloading an available release, badge shows percentage and popover shows progress bar", async () => {
  installBridge({
    status: "downloading",
    currentVersion: "1.7.0",
    readyVersion: null,
    installsInPlace: true,
    progress: { downloaded: 50, total: 200, phase: "downloading" },
    release: { status: "available", latestVersion: "1.8.0" },
  });
  const view = await render(createElement(UpdateBadge));
  await view.act(flush);
  const trigger = view.container.querySelector("button");
  assert.ok(trigger);
  assert.equal(trigger.textContent, "25%");
  await view.act(async () => {
    const doc = view.container.ownerDocument;
    const win = doc.defaultView;
    const down = new win.Event("pointerdown", { bubbles: true, cancelable: true });
    Object.assign(down, { button: 0, ctrlKey: false });
    trigger.dispatchEvent(down);
    const key = new win.Event("keydown", { bubbles: true, cancelable: true });
    Object.assign(key, { key: "Enter" });
    trigger.dispatchEvent(key);
    await flush();
  });
  const doc = view.container.ownerDocument;
  const bar = doc.querySelector("[role='progressbar']");
  assert.ok(bar, "popover renders a progressbar while downloading");
  assert.equal(bar.getAttribute("aria-valuenow"), "50");
  assert.equal(bar.getAttribute("aria-valuemax"), "200");
  assert.ok(doc.body.textContent.includes("Updating to 1.8.0"));
  assert.ok(!doc.body.textContent.includes("Download update"), "no silent disabled Download update button");
  await view.unmount();
});

test("while installing, badge indicates activity and aria-label describes restart", async () => {
  installBridge({
    status: "installing",
    currentVersion: "1.7.0",
    readyVersion: "1.8.0",
    installsInPlace: true,
    progress: { downloaded: 0, total: 0, phase: "quiescing" },
  });
  const view = await render(createElement(UpdateBadge));
  await view.act(flush);
  const trigger = view.container.querySelector("button");
  assert.ok(trigger);
  assert.equal(trigger.textContent, "…");
  assert.equal(trigger.getAttribute("aria-label"), "Saving running tasks…");
  await view.unmount();
});
