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
  await openBadgePopover(view, trigger);
  const doc = view.container.ownerDocument;
  const bar = doc.querySelector("[role='progressbar']");
  assert.ok(bar, "popover renders a progressbar while downloading");
  assert.equal(bar.getAttribute("aria-valuenow"), "50");
  assert.equal(bar.getAttribute("aria-valuemax"), "200");
  assert.ok(doc.body.textContent.includes("Updating to 1.8.0"));
  assert.ok(!doc.body.textContent.includes("Download update"), "no silent disabled Download update button");
  await view.unmount();
});

test("while reconnecting after a network blip, badge keeps percentage and popover shows reconnecting progress", async () => {
  installBridge({
    status: "downloading",
    currentVersion: "1.11.0",
    readyVersion: null,
    installsInPlace: true,
    progress: { downloaded: 50, total: 200, phase: "retrying" },
    release: { status: "available", latestVersion: "1.11.1" },
  });
  const view = await render(createElement(UpdateBadge));
  await view.act(flush);
  const trigger = view.container.querySelector("button");
  assert.ok(trigger);
  assert.equal(trigger.textContent, "25%");
  await openBadgePopover(view, trigger);
  const doc = view.container.ownerDocument;
  assert.ok(doc.body.textContent.includes("Reconnecting… 25%"));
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

async function openBadgePopover(view, trigger) {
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
}

test("raw curl timeouts in available error state are formatted cleanly and wrap", async () => {
  installBridge({
    status: "error",
    currentVersion: "1.10.0",
    readyVersion: null,
    installsInPlace: true,
    release: { status: "available", latestVersion: "1.11.0" },
    error: "https://github.com/Fzkuji/OpenProgram/releases/download/updates/channel.json could not be read (curl exit 28: curl: (28) Failed to connect to github.com port 443 after 15006 ms: Timeout was reached)",
  });
  const view = await render(createElement(UpdateBadge));
  await view.act(flush);
  const trigger = view.container.querySelector("button");
  assert.ok(trigger);
  await openBadgePopover(view, trigger);
  const doc = view.container.ownerDocument;
  assert.ok(doc.body.textContent.includes("Couldn't reach GitHub right now. Try again in a moment."));
  assert.equal(doc.body.textContent.includes("curl exit 28"), false);
  assert.equal(doc.body.textContent.includes("https://github.com"), false);
  const note = [...doc.querySelectorAll("p")].find((el) => el.textContent.includes("Couldn't reach GitHub"));
  assert.ok(note);
  assert.ok(note.className.includes("[overflow-wrap:anywhere]"));
  await view.unmount();
});

test("unexpected error text in update badge popover carries overflow-wrap", async () => {
  installBridge({
    status: "error",
    currentVersion: "1.10.0",
    readyVersion: null,
    installsInPlace: true,
    release: { status: "available", latestVersion: "1.11.0" },
    error: "https://example.com/very/long/unbreakable/update/path/that/must/wrap",
  });
  const view = await render(createElement(UpdateBadge));
  await view.act(flush);
  const trigger = view.container.querySelector("button");
  assert.ok(trigger);
  await openBadgePopover(view, trigger);
  const doc = view.container.ownerDocument;
  const note = [...doc.querySelectorAll("p")].find((el) => el.textContent.includes("very/long/unbreakable"));
  assert.ok(note);
  assert.ok(note.className.includes("[overflow-wrap:anywhere]"));
  await view.unmount();
});

test("synced external-app activity does not treat OpenProgram as busy in the update popover", async () => {
  const { useAppActivity } = await import("@/lib/chat/run/app-activity");
  const { useSessionStore } = await import("@/lib/session-store");
  useAppActivity.setState({ bySession: { ext1: { state: "thinking", app: "Antigravity" } } });
  useSessionStore.setState({
    runningTasks: { remote1: { session_id: "remote1", msg_id: "m1" } },
    conversations: { remote1: { id: "remote1", title: "Remote", machine_id: "gpu-box" } },
  });
  try {
    globalThis.__bridge = {
      updates: {
        getState: async () => ({
          status: "ready",
          currentVersion: "1.15.7",
          readyVersion: "1.15.8",
          requiresRestart: true,
          installsInPlace: true,
          release: { status: "available", latestVersion: "1.15.8" },
        }),
        onState: () => () => {},
        install: async () => null,
        installWhenIdle: async () => null,
        openRelease: async () => null,
      },
    };
    const view = await render(createElement(UpdateBadge));
    await view.act(flush);
    const trigger = view.container.querySelector("button");
    assert.ok(trigger);
    await openBadgePopover(view, trigger);
    const doc = view.container.ownerDocument;
    assert.equal(doc.body.textContent.includes("A task is running now"), false);
    assert.equal(doc.body.textContent.includes("Update when idle"), false);
    assert.ok(doc.body.textContent.includes("Restart to update"));
    await view.unmount();
  } finally {
    useAppActivity.setState({ bySession: {} });
    useSessionStore.setState({ runningTasks: {}, conversations: {} });
  }
});
