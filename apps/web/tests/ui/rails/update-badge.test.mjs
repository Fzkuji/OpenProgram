import assert from "node:assert/strict";
import { afterEach, test } from "node:test";

import { installLoader, STUBS } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/components/solar-icons": "export const SolarIcon = () => null;",
  },
  replace: {
    "/lib/desktop/desktop-bridge.ts": "export const desktopBridge = () => globalThis.__bridge ?? null;",
    "/lib/desktop/bridge/bridge-api.ts": "export const desktopBridge = () => globalThis.__bridge ?? null;",
  },
});
const window = installDom();
globalThis.getComputedStyle ??= window.getComputedStyle?.bind(window) ?? (() => ({ animationName: "none" }));
globalThis.NodeFilter ??= window.NodeFilter ?? { SHOW_ELEMENT: 1, FILTER_ACCEPT: 1, FILTER_REJECT: 2, FILTER_SKIP: 3 };

const { createElement } = await import("react");
const { UpdateBadge, parseReleaseHighlights } = await import("@/components/sidebar/update-badge");

const flush = () => new Promise((resolve) => setTimeout(resolve, 0));

function installBridge(state) {
  globalThis.__bridge = {
    updates: {
      getState: async () => state,
      onState: () => () => {},
      install: async () => null,
      download: async () => null,
      openRelease: async () => null,
    },
  };
}

afterEach(() => { delete globalThis.__bridge; });

async function openBadgePopover(view, trigger) {
  await view.act(async () => {
    const doc = view.container.ownerDocument;
    const win = doc.defaultView;
    trigger.dispatchEvent(new win.Event("click", { bubbles: true, cancelable: true }));
    await flush();
  });
}

test("parseReleaseHighlights extracts numbered summary lines and counts overflow", () => {
  const sample = [
    "# OpenProgram 1.18.1 Release Notes",
    "",
    "1. **Voice notes** arrive with `async` transcription.",
    "2. Memory adds dual-layer routing.",
    "3. Workbench V2 ships.",
    "4. Extra fourth item.",
    "",
    "## New features",
    "- Long paragraph",
  ].join("\n");
  assert.deepEqual(parseReleaseHighlights(sample, 3), {
    items: [
      "Voice notes arrive with async transcription.",
      "Memory adds dual-layer routing.",
      "Workbench V2 ships.",
    ],
    extraCount: 1,
  });
});

test("a prepared update renders a compact success icon button in the footer", async () => {
  installBridge({
    status: "ready",
    currentVersion: "1.4.0",
    readyVersion: "1.5.0",
    installsInPlace: true,
    release: {
      status: "available",
      latestVersion: "1.5.0",
      releaseNotes: "# Notes\n1. Faster startup.\n2. Cleaner update card.",
    },
  });
  const view = await render(createElement(UpdateBadge));
  await view.act(flush);
  const buttons = view.container.querySelectorAll("button");
  assert.equal(buttons.length, 1);
  assert.equal(buttons[0].getAttribute("data-tone"), "success");
  assert.equal(buttons[0].getAttribute("aria-label"), "OpenProgram 1.5.0 is ready");
  await openBadgePopover(view, buttons[0]);
  const doc = view.container.ownerDocument;
  assert.ok(doc.body.textContent.includes("Ready to update"));
  assert.ok(doc.body.textContent.includes("1.4.0"));
  assert.ok(doc.body.textContent.includes("1.5.0"));
  assert.ok(doc.body.textContent.includes("Faster startup."));
  assert.ok(doc.body.textContent.includes("Restart to update"));
  await view.unmount();
});

test("nothing shows before an update is prepared or available", async () => {
  installBridge({ status: "downloading", currentVersion: "1.4.0", readyVersion: null });
  const view = await render(createElement(UpdateBadge));
  await view.act(flush);
  assert.equal(view.container.querySelector("button"), null);
  await view.unmount();
});

test("while downloading an available release, button shows progress ring and popover shows progress bar and pipeline", async () => {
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
  assert.equal(trigger.getAttribute("data-tone"), "progress");
  assert.ok(trigger.querySelector("svg circle"), "button renders circular progress ring");
  assert.equal(trigger.querySelector("[data-turning]"), null, "a ring that shows a percentage stands still");
  await openBadgePopover(view, trigger);
  const doc = view.container.ownerDocument;
  const bar = doc.querySelector("[role='progressbar']");
  assert.ok(bar, "popover renders a progressbar while downloading");
  assert.equal(bar.getAttribute("aria-valuenow"), "50");
  assert.equal(bar.getAttribute("aria-valuemax"), "200");
  assert.ok(doc.body.textContent.includes("Updating OpenProgram"));
  assert.ok(doc.body.textContent.includes("25%"));
  assert.ok(doc.body.textContent.includes("Check"));
  assert.ok(doc.body.textContent.includes("Verify"));
  await view.unmount();
});

test("while reconnecting after a network blip, popover shows reconnecting progress", async () => {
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
  await openBadgePopover(view, trigger);
  const doc = view.container.ownerDocument;
  assert.ok(doc.body.textContent.includes("Reconnecting… 25%"));
  await view.unmount();
});

test("while installing, button shows spinning progress ring instead of ellipsis text", async () => {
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
  assert.equal(trigger.textContent.trim(), "");
  assert.ok(trigger.querySelector("[data-turning] > svg circle"), "the ring turns while there is no percentage");
  assert.equal(trigger.getAttribute("aria-label"), "Saving running tasks…");
  await view.unmount();
});

test("the App's reason of a failed update shows in danger tone with overflow-wrap", async () => {
  installBridge({
    status: "error",
    currentVersion: "1.10.0",
    readyVersion: null,
    installsInPlace: true,
    release: { status: "available", latestVersion: "1.11.0" },
    error: "OpenProgram couldn't reach GitHub right now. Try again in a moment.",
  });
  const view = await render(createElement(UpdateBadge));
  await view.act(flush);
  const trigger = view.container.querySelector("button");
  assert.ok(trigger);
  assert.equal(trigger.getAttribute("data-tone"), "danger");
  await openBadgePopover(view, trigger);
  const doc = view.container.ownerDocument;
  const note = [...doc.querySelectorAll("p")].find((el) => el.textContent.includes("couldn't reach GitHub right now"));
  assert.ok(note);
  assert.ok(note.className.includes("[overflow-wrap:anywhere]"));
  assert.ok(doc.body.textContent.includes("Retry"));
  await view.unmount();
});

test("unexpected error text in update popover carries overflow-wrap", async () => {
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
