import test from "node:test";
import assert from "node:assert/strict";
import {
  DEFAULT_LIVE_CONTROL_MODE,
  LIVE_CONTROL_APPLICATION,
  liveControlEnabled,
  resolveInitialLiveControlMode,
} from "../../lib/live-control/live-control-application.ts";

const row = (enabled) => ({ id: LIVE_CONTROL_APPLICATION, enabled, loaded: enabled, entries: [] });

test("live control is offered only while the live_control application is enabled", () => {
  assert.equal(LIVE_CONTROL_APPLICATION, "live_control");
  assert.equal(liveControlEnabled([row(true)]), true);
  assert.equal(liveControlEnabled([row(false)]), false);
  assert.equal(liveControlEnabled([]), false);
  assert.equal(liveControlEnabled([{ id: "workflow_recording", enabled: true, loaded: true, entries: [] }]), false);
});

test("live-control HUD page uses shared Nova UI primitives and owner-auth bootstrap", async () => {
  const { readFile } = await import("node:fs/promises");
  const { fileURLToPath } = await import("node:url");
  const { dirname, join } = await import("node:path");
  const here = dirname(fileURLToPath(import.meta.url));
  const hudSource = await readFile(join(here, "../../app/menu-overlay/live-control/page.tsx"), "utf8");
  assert.doesNotMatch(hudSource, /<button\b/, "HUD uses shared Button instead of raw <button>");
  assert.doesNotMatch(hudSource, /<input\b/, "HUD uses shared Input instead of raw <input>");
  assert.match(hudSource, /ToggleGroup/);
  assert.match(hudSource, /MotionDrawer/);
  assert.match(hudSource, /MorphLabel/);
  assert.match(hudSource, /jsonFetch/);
  assert.match(hudSource, /waitForOwnerAuthBootstrap/);
  assert.match(hudSource, /session\.stopped/);
  assert.match(hudSource, /stopMic|stopRecorder/);
  assert.match(hudSource, /指导/);
  assert.match(hudSource, /后台/);
  assert.match(hudSource, /接管/);
  assert.doesNotMatch(hudSource, /confirm\/|needs-drive|允许/, "nothing waits for a click");
  assert.match(hudSource, /\/api\/system\/access\//);
});

test("default live control mode is background, remembers guide/background, never remembers drive", () => {
  assert.equal(DEFAULT_LIVE_CONTROL_MODE, "background");
  assert.equal(resolveInitialLiveControlMode(null, null), "background");
  assert.equal(resolveInitialLiveControlMode(null, "dry-run"), "dry-run");
  assert.equal(resolveInitialLiveControlMode(null, "background"), "background");
  assert.equal(resolveInitialLiveControlMode(null, "drive"), "background");
  assert.equal(resolveInitialLiveControlMode("drive", "background"), "background");
  assert.equal(resolveInitialLiveControlMode("dry-run", "background"), "dry-run");
});
