import assert from "node:assert/strict";
import { afterEach, test } from "node:test";

import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/components/solar-icons": "export const SolarIcon = () => null;",
    "@/components/avatar": "export const Avatar = () => null; export const AvatarPicker = () => null;",
  },
  // By path: the section reaches it through use-desktop-bridge's relative import
  // (bridge-api) and the full bridge (desktop-bridge).
  replace: { "/lib/desktop/desktop-bridge.ts": "export const desktopBridge = () => globalThis.__bridge ?? null;", "/lib/desktop/bridge/bridge-api.ts": "export const desktopBridge = () => globalThis.__bridge ?? null;" },
});
const window = installDom();
// The Switch looks for an enclosing form.
globalThis.HTMLFormElement = window.HTMLFormElement;

const { createElement } = await import("react");
const { ApplicationSection } = await import("@/components/settings/sections/application-section");
const { invalidateAllSettings } = await import("@/lib/prefs/settings-cache");

const flush = () => new Promise((resolve) => setTimeout(resolve, 0));

function updateState(patch = {}) {
  return {
    status: "idle", currentVersion: "1.4.0", automaticChecks: true, checkedAt: null,
    release: null, progress: null, error: null, ...patch,
  };
}

/** A desktop bridge whose `updates` records calls and lets the test push state. */
function installBridge(initial, overrides = {}) {
  const calls = [];
  let push = () => {};
  const updates = {
    getState: async () => initial,
    onState: (cb) => { push = cb; return () => { push = () => {}; }; },
    check: async () => { calls.push("check"); return null; },
    download: async () => { calls.push("download"); return null; },
    openRelease: async () => { calls.push("openRelease"); return null; },
    setAutomaticChecks: async (on) => { calls.push(["automatic", on]); return null; },
    ...overrides,
  };
  globalThis.__bridge = { updates };
  return { calls, push: (state) => push(state) };
}

async function mount() {
  const view = await render(createElement(ApplicationSection));
  await view.act(flush);
  return view;
}
const status = (root) => root.querySelector("[aria-atomic=true]");
const button = (root, label) => [...root.querySelectorAll("button")].find((el) => el.textContent === label);
const actionButtons = (root) => [...root.querySelectorAll('button[data-slot="button"]:not([data-variant="link"])')];

afterEach(() => {
  delete globalThis.__bridge;
  delete globalThis.fetch;
  invalidateAllSettings();
});

test("an idle status is a polite live status line with the version from the bridge", async () => {
  installBridge(updateState());
  const view = await mount();
  const line = status(view.container);
  assert.equal(line.getAttribute("role"), "status");
  assert.equal(line.getAttribute("aria-live"), "polite");
  assert.equal(line.textContent, "Not checked");
  assert.ok(view.container.textContent.includes("1.4.0"));
  assert.equal(view.container.textContent.includes("openprogram upgrade"), false);
  await view.unmount();
});

test("a download in progress is a progressbar with its byte counts, not a live region", async () => {
  installBridge(updateState({ status: "downloading", progress: { downloaded: 50, total: 200 } }));
  const view = await mount();
  const line = status(view.container);
  assert.equal(line.getAttribute("role"), "progressbar");
  assert.equal(line.hasAttribute("aria-live"), false);
  assert.equal(line.getAttribute("aria-valuemin"), "0");
  assert.equal(line.getAttribute("aria-valuemax"), "200");
  assert.equal(line.getAttribute("aria-valuenow"), "50");
  assert.match(line.textContent, /\(25%\)/);
  assert.ok(line.querySelector("[aria-hidden='true']"));
  assert.equal(button(view.container, "Check now"), undefined, "no Check now while downloading");
  assert.deepEqual(actionButtons(view.container).map((el) => el.disabled), [true]);
  await view.unmount();
});

test("an initial or indeterminate phase never renders 0 / 0 bytes and shows phase label", async () => {
  installBridge(updateState({
    status: "downloading",
    progress: { downloaded: 0, total: 0, phase: "checking" },
    release: { status: "available", latestVersion: "1.8.0", installsInPlace: true },
  }));
  const view = await mount();
  const line = status(view.container);
  assert.equal(line.getAttribute("role"), "progressbar");
  assert.equal(line.hasAttribute("aria-valuenow"), false);
  assert.equal(line.textContent, "Checking update…");
  assert.ok(!line.textContent.includes("0 / 0"));
  assert.ok(line.querySelector(".updateProgressIndeterminate"));

  installBridge(updateState({ status: "downloading", progress: null }));
  const fallback = await mount();
  assert.equal(status(fallback.container).textContent, "Preparing update…");
  assert.ok(!status(fallback.container).textContent.includes("0 / 0"));
  await fallback.unmount();
  await view.unmount();
});

test("retrying phase keeps byte progress bar and reports Reconnecting", async () => {
  installBridge(updateState({
    status: "downloading",
    progress: { downloaded: 50, total: 200, phase: "retrying" },
  }));
  const view = await mount();
  const line = status(view.container);
  assert.equal(line.getAttribute("role"), "progressbar");
  assert.equal(line.getAttribute("aria-valuenow"), "50");
  assert.match(line.textContent, /Reconnecting….*25%/);
  await view.unmount();
});

test("verifying phase renders Verifying update… instead of byte counters", async () => {
  installBridge(updateState({ status: "downloading", progress: { downloaded: 0, total: 0, phase: "verifying" } }));
  const view = await mount();
  assert.equal(status(view.container).textContent, "Verifying update…");
  await view.unmount();
});

test("a failed check says so in words and shows the error text in the row", async () => {
  const bridge = installBridge(updateState());
  const view = await mount();
  await view.act(() => bridge.push(updateState({ status: "error", error: "ENOTFOUND github.com" })));
  const line = status(view.container);
  assert.equal(line.textContent, "Update check failed");
  assert.ok(view.container.textContent.includes("ENOTFOUND github.com"));
  assert.equal(line.hasAttribute("title"), false);
  await view.unmount();
});

test("an action that throws reports Update check failed with the message in the row", async () => {
  installBridge(updateState(), { check: async () => { throw new Error("offline"); } });
  const view = await mount();
  await view.act(async () => { button(view.container, "Check now").click(); await flush(); });
  const line = status(view.container);
  assert.equal(line.textContent, "Update check failed");
  assert.ok(view.container.textContent.includes("offline"));
  await view.unmount();
});

test("raw curl timeouts in settings row show concise network guidance without raw URL", async () => {
  const bridge = installBridge(updateState());
  const view = await mount();
  await view.act(() => bridge.push(updateState({
    status: "error",
    errorActivity: "download",
    error: "https://github.com/Fzkuji/OpenProgram/releases/download/updates/channel.json could not be read (curl exit 28: curl: (28) Failed to connect to github.com port 443 after 15006 ms: Timeout was reached)",
  })));
  const line = status(view.container);
  assert.equal(line.textContent, "Download failed");
  assert.ok(view.container.textContent.includes("Couldn't reach GitHub right now. Try again in a moment."));
  assert.equal(view.container.textContent.includes("curl exit 28"), false);
  assert.equal(view.container.textContent.includes("https://github.com"), false);
  await view.unmount();
});

test("an available release shows its date and offers download and the release page", async () => {
  const bridge = installBridge(updateState({
    status: "available",
    release: { status: "available", latestVersion: "1.5.0", publishedAt: "2026-10-01T00:00:00Z", releaseNotes: "Faster `load_unfrozen` path." },
  }));
  const view = await mount();
  assert.equal(status(view.container).textContent, "OpenProgram 1.5.0 is available");
  assert.ok(view.container.textContent.includes("Published"));
  assert.ok(view.container.textContent.includes("Faster load_unfrozen path."));
  assert.equal(view.container.textContent.includes("`load_unfrozen`"), false);
  assert.equal(button(view.container, "Check now"), undefined);
  assert.deepEqual(actionButtons(view.container).map((el) => el.textContent), ["Download and open installer"]);
  await view.act(async () => {
    button(view.container, "Download and open installer").click();
    button(view.container, "View release").click();
    await flush();
  });
  assert.deepEqual(bridge.calls, ["download", "openRelease"]);
  await view.unmount();
});

test("a prepared update offers Restart to update instead of a download", async () => {
  const bridge = installBridge(updateState({
    status: "ready",
    readyVersion: "1.5.0",
    installsInPlace: true,
    release: { status: "available", latestVersion: "1.5.0", publishedAt: "", releaseNotes: "" },
  }), { install: async () => { bridge.calls.push("install"); return null; } });
  const view = await mount();
  assert.equal(status(view.container).textContent, "OpenProgram 1.5.0 is ready. Restart to update.");
  assert.equal(button(view.container, "Download and open installer"), undefined);
  assert.equal(button(view.container, "Download update"), undefined);
  await view.act(async () => { button(view.container, "Restart to update").click(); await flush(); });
  assert.deepEqual(bridge.calls, ["install"]);
  await view.unmount();
});

test("without the desktop bridge the section shows the CLI upgrade commands and the server's version", async () => {
  const requests = [];
  globalThis.fetch = async (url) => {
    requests.push(String(url));
    return { ok: true, json: async () => ({ currentVersion: "1.3.2", installType: "source_checkout" }) };
  };
  const view = await mount();
  assert.deepEqual(requests, ["/api/system/version"]);
  const codes = [...view.container.querySelectorAll("code")].map((code) => code.textContent);
  assert.deepEqual(codes, ["openprogram upgrade --check", "openprogram upgrade"]);
  assert.ok(view.container.textContent.includes("1.3.2"));
  assert.ok(view.container.textContent.includes("Source checkout"));
  assert.equal(status(view.container), null, "no update status without the bridge");
  await view.unmount();
});

test("not-published with no release metadata does not print undefined", async () => {
  installBridge(updateState({ status: "not-published", release: null }));
  const view = await mount();
  const text = status(view.container).textContent;
  assert.equal(text, "This release has no installer for this computer yet");
  assert.ok(!text.includes("undefined"));
  await view.unmount();
});

test("revisiting ApplicationSection with the same bridge renders cached update state immediately", async () => {
  installBridge(updateState({ status: "up-to-date", currentVersion: "1.11.0" }));
  const first = await mount();
  assert.equal(status(first.container).textContent, "Up to date");
  await first.unmount();

  let resolvePending;
  globalThis.__bridge.updates.getState = () => new Promise((resolve) => { resolvePending = resolve; });
  const second = await render(createElement(ApplicationSection));
  assert.equal(status(second.container).textContent, "Up to date");
  assert.ok(second.container.textContent.includes("1.11.0"));
  resolvePending(updateState({ status: "up-to-date", currentVersion: "1.11.0" }));
  await second.act(flush);
  await second.unmount();
});

test("clicking Check now immediately shows Checking… before IPC settles", async () => {
  let resolveCheck;
  installBridge(updateState({ status: "up-to-date" }), {
    check: () => new Promise((resolve) => { resolveCheck = resolve; }),
  });
  const view = await mount();
  assert.equal(status(view.container).textContent, "Up to date");

  await view.act(async () => {
    button(view.container, "Check now").click();
  });
  assert.equal(status(view.container).textContent, "Checking…");
  assert.equal(button(view.container, "Check now").disabled, true);

  await view.act(async () => {
    resolveCheck(updateState({ status: "up-to-date" }));
    await flush();
  });
  assert.equal(status(view.container).textContent, "Up to date");
  assert.equal(button(view.container, "Check now").disabled, false);
  await view.unmount();
});

test("when desktop bridge returns null (development build), shows dev deploy notice instead of dead Check now", async () => {
  const requests = [];
  globalThis.fetch = async (url) => {
    requests.push(String(url));
    return { ok: true, json: async () => ({ currentVersion: "1.11.0", installType: "source_checkout" }) };
  };
  installBridge(null);
  const view = await mount();
  await view.act(flush);
  assert.deepEqual(requests, ["/api/system/version"]);
  assert.ok(view.container.textContent.includes("1.11.0"));
  assert.ok(view.container.textContent.includes("Development build"));
  assert.ok(view.container.textContent.includes("openprogram dev deploy"));
  assert.equal(button(view.container, "Check now"), undefined);
  await view.unmount();
});

test("in-place hot update offers Update now without Restart to update", async () => {
  const bridge = installBridge(updateState({
    status: "ready",
    readyVersion: "1.5.0",
    requiresRestart: false,
    installsInPlace: true,
    release: { status: "available", latestVersion: "1.5.0", publishedAt: "", releaseNotes: "" },
  }), { install: async () => { bridge.calls.push("install"); return null; } });
  const view = await mount();
  assert.equal(status(view.container).textContent, "OpenProgram 1.5.0 is ready to apply.");
  assert.equal(button(view.container, "Restart to update"), undefined);
  await view.act(async () => { button(view.container, "Update now").click(); await flush(); });
  assert.deepEqual(bridge.calls, ["install"]);
  await view.unmount();
});

test("scheduled idle update shows waiting status and Cancel auto-update button", async () => {
  const bridge = installBridge(updateState({
    status: "ready",
    readyVersion: "1.5.0",
    requiresRestart: false,
    scheduledInstall: true,
    installsInPlace: true,
    release: { status: "available", latestVersion: "1.5.0", publishedAt: "", releaseNotes: "" },
  }), {
    install: async () => { bridge.calls.push("install"); return null; },
    cancelScheduledInstall: async () => { bridge.calls.push("cancel"); return null; },
  });
  const view = await mount();
  assert.equal(status(view.container).textContent, "OpenProgram 1.5.0 is ready. Waiting for running tasks to finish…");
  assert.equal(button(view.container, "Check now"), undefined);
  assert.deepEqual(actionButtons(view.container).map((el) => el.textContent), ["Cancel auto-update", "Update now"]);
  await view.act(async () => {
    button(view.container, "Cancel auto-update").click();
    await flush();
  });
  assert.deepEqual(bridge.calls, ["cancel"]);
  await view.unmount();
});

test("the choice of automatic updates is shown and changed", async () => {
  const bridge = installBridge(updateState({ autoInstall: "small" }), {
    setAutoInstall: async (mode) => {
      bridge.calls.push(["autoInstall", mode]);
      return updateState({ autoInstall: mode });
    },
  });
  const view = await mount();
  const group = view.container.querySelector('[aria-label="Install updates automatically"]');
  const chosen = () => group.querySelector("[data-state=on]").textContent;
  assert.equal(chosen(), "Small updates");
  await view.act(async () => { button(group, "All").click(); await flush(); });
  assert.deepEqual(bridge.calls, [["autoInstall", "all"]]);
  assert.equal(chosen(), "All");
  await view.unmount();
});

test("an App without the choice does not offer it", async () => {
  installBridge(updateState());
  const view = await mount();
  assert.equal(view.container.querySelector('[aria-label="Install updates automatically"]'), null);
  await view.unmount();
});

test("new pages go in while a task runs, without a warning about it", async () => {
  const { useSessionStore } = await import("@/lib/session-store");
  useSessionStore.setState({ runningTasks: { s1: { runId: "r1" } } });
  try {
    installBridge(updateState({
      status: "ready", readyVersion: "1.5.0", requiresRestart: false, restart: "none", installsInPlace: true,
      release: { status: "available", latestVersion: "1.5.0", publishedAt: "", releaseNotes: "" },
    }), { install: async () => null, installWhenIdle: async () => null });
    const view = await mount();
    assert.ok(!view.container.textContent.includes("A task is running now"));
    assert.deepEqual(actionButtons(view.container).map((el) => el.textContent), ["Update now"]);
    await view.unmount();
  } finally {
    useSessionStore.setState({ runningTasks: {} });
  }
});

test("available update while tasks are running keeps Download update as the single primary action", async () => {
  const { useSessionStore } = await import("@/lib/session-store");
  useSessionStore.setState({ runningTasks: { s1: { runId: "r1" } } });
  try {
    installBridge(updateState({
      status: "available",
      installsInPlace: true,
      release: { status: "available", latestVersion: "1.5.4", publishedAt: "", releaseNotes: "Fixes `load_unfrozen`." },
    }), {
      installWhenIdle: async () => updateState({ scheduledInstall: true }),
    });
    const view = await mount();
    assert.equal(button(view.container, "Download & update when idle"), undefined);
    const buttons = actionButtons(view.container);
    assert.equal(buttons.length, 1);
    assert.equal(buttons[0].textContent, "Download update");
    assert.equal(buttons[0].getAttribute("data-variant"), "default");
    await view.unmount();
  } finally {
    useSessionStore.setState({ runningTasks: {} });
  }
});

test("ready update while tasks are running keeps Restart to update primary and Update when idle secondary", async () => {
  const { useSessionStore } = await import("@/lib/session-store");
  useSessionStore.setState({ runningTasks: { s1: { runId: "r1" } } });
  try {
    installBridge(updateState({
      status: "ready",
      readyVersion: "1.5.4",
      requiresRestart: true,
      installsInPlace: true,
      release: { status: "available", latestVersion: "1.5.4", publishedAt: "", releaseNotes: "" },
    }), {
      install: async () => null,
      installWhenIdle: async () => null,
    });
    const view = await mount();
    const buttons = actionButtons(view.container);
    assert.deepEqual(buttons.map((el) => el.textContent), ["Update when idle", "Restart to update"]);
    assert.equal(buttons[0].getAttribute("data-variant"), "elevated");
    assert.equal(buttons[1].getAttribute("data-variant"), "default");
    await view.unmount();
  } finally {
    useSessionStore.setState({ runningTasks: {} });
  }
});

test("ready update ignores synced external-app activity and remote-machine tasks", async () => {
  const { useAppActivity } = await import("@/lib/chat/run/app-activity");
  const { useSessionStore } = await import("@/lib/session-store");
  useAppActivity.setState({ bySession: { ext1: { state: "tool", tool: "bash", app: "Claude" } } });
  useSessionStore.setState({
    runningTasks: { remote1: { runId: "r-remote" } },
    conversations: { remote1: { id: "remote1", title: "Remote", machine_id: "gpu-box" } },
  });
  try {
    installBridge(updateState({
      status: "ready",
      readyVersion: "1.15.8",
      requiresRestart: true,
      installsInPlace: true,
      release: { status: "available", latestVersion: "1.15.8", publishedAt: "", releaseNotes: "" },
    }), {
      install: async () => null,
      installWhenIdle: async () => null,
    });
    const view = await mount();
    assert.equal(view.container.textContent.includes("A task is running now"), false);
    assert.deepEqual(actionButtons(view.container).map((el) => el.textContent), ["Restart to update"]);
    await view.unmount();
  } finally {
    useAppActivity.setState({ bySession: {} });
    useSessionStore.setState({ runningTasks: {}, conversations: {} });
  }
});
