// A conversation being answered in its own app (the Claude app, Codex) shows
// running: a client learns it from the session list when it connects, and
// from each `app_activity` frame after that, until the turn there ends.
import assert from "node:assert/strict";
import { test } from "node:test";

import { installLoader } from "../../_support/load.mjs";

installLoader();

const { handleAppActivity, useAppActivity } = await import("../../../lib/chat/run/app-activity.ts");

test("the session list says which conversations are being answered in their app", () => {
  useAppActivity.getState().seed([
    { id: "claude", app_activity: { state: "tool", tool: "bash", app: "Claude" } },
    { id: "idle", app_activity: null },
    { id: "odd", app_activity: { state: "dancing" } },
  ]);
  assert.deepEqual(Object.keys(useAppActivity.getState().bySession), ["claude"]);
});

test("each frame moves one conversation on, and the turn's end clears it", () => {
  useAppActivity.getState().seed([]);
  handleAppActivity({ session_id: "codex", activity: { state: "thinking", app: "Codex" } });
  assert.equal(useAppActivity.getState().bySession.codex.state, "thinking");
  const before = useAppActivity.getState().bySession;
  handleAppActivity({ session_id: "other", activity: null });
  assert.equal(useAppActivity.getState().bySession, before, "a clear of a conversation not shown changes nothing");
  handleAppActivity({ session_id: "codex", activity: null });
  assert.deepEqual(useAppActivity.getState().bySession, {});
});
