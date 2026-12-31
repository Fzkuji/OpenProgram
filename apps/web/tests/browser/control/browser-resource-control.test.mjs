import test from "node:test";
import assert from "node:assert/strict";
import {
  clearMarkersOnDisconnect,
  displayedControlState,
  liveOperationMarker,
  operationHistory,
  presentedControlState,
  recordOperationCue,
  resetBrowserControl,
  setRunningConversations,
  toggleShowActions,
} from "../../../lib/browser/control/browser-control.ts";
import { setBrowserConnection } from "../../../lib/chat/resources/session-resources.ts";

function resource(overrides = {}) {
  return {
    id: "assoc-a",
    resourceId: "page-a",
    tabId: "w:a",
    conversationSessionId: "a",
    generation: 1,
    controlState: "active",
    ...overrides,
  };
}

test("a page shows the Agent operating it only while its conversation runs", () => {
  resetBrowserControl();
  setBrowserConnection(true);
  setRunningConversations(["a"]);
  assert.equal(presentedControlState(resource()), "active");
  assert.equal(presentedControlState(resource({ controlState: "yielding" })), "active");
  setRunningConversations([]);
  for (const controlState of ["active", "yielding", "stop_unconfirmed"]) {
    assert.equal(presentedControlState(resource({ controlState })), "idle", controlState);
  }
  assert.equal(presentedControlState(resource({ controlState: "waiting" })), "waiting");
});

test("show actions and history stay independent from pause and follow", () => {
  resetBrowserControl();
  const validPoint = { x: 10, y: 20, width: 100, height: 80 };
  recordOperationCue({
    resourceId: "page-a",
    generation: 1,
    operation: { id: "op-1", action: "click", phase: "acknowledged", frame_id: "frame-1", geometry_revision: 3, point: validPoint },
  });
  assert.equal(toggleShowActions(), false);
  assert.equal(liveOperationMarker("page-a"), null);
  assert.equal(toggleShowActions(), true);
  assert.equal(liveOperationMarker("page-a"), null);
  recordOperationCue({
    resourceId: "page-a",
    generation: 1,
    operation: { id: "op-2", action: "click", phase: "acknowledged", frame_id: "frame-1", geometry_revision: 3, point: validPoint },
    now: 10,
    ttlMs: 100,
  });
  assert.equal(liveOperationMarker("page-a", { generation: 1, now: 50 })?.id, "op-2");
  assert.equal(liveOperationMarker("page-a", { generation: 2, now: 50 }), null);
  assert.equal(liveOperationMarker("page-a", { generation: 1, now: 200 }), null);
  assert.deepEqual(operationHistory("page-a").map(item => item.id), ["op-1", "op-2"]);
});

test("live markers require frame viewport and geometry and do not remint the same operation", () => {
  resetBrowserControl();
  const operation = {
    id: "op-replay",
    action: "click",
    phase: "acknowledged",
    frame_id: "frame-1",
    geometry_revision: 4,
    point: { x: 400, y: 300, width: 800, height: 600 },
  };
  recordOperationCue({ resourceId: "page-a", generation: 1, operation: { ...operation, frame_id: undefined, point: { x: 400, y: 300, width: 800, height: 600 } }, now: 0, ttlMs: 50 });
  assert.equal(liveOperationMarker("page-a", { generation: 1, now: 10 }), null);
  resetBrowserControl();
  recordOperationCue({ resourceId: "page-a", generation: 1, operation, geometryRevision: 9, now: 0, ttlMs: 50 });
  assert.equal(liveOperationMarker("page-a", { generation: 1, now: 10 }), null);
  resetBrowserControl();
  recordOperationCue({ resourceId: "page-a", generation: 1, operation, geometryRevision: 4, now: 0, ttlMs: 50 });
  assert.equal(liveOperationMarker("page-a", { generation: 1, now: 10 })?.id, "op-replay");
  assert.equal(liveOperationMarker("page-a", { generation: 1, now: 60 }), null);
  recordOperationCue({ resourceId: "page-a", generation: 1, operation, geometryRevision: 4, now: 70, ttlMs: 50 });
  assert.equal(liveOperationMarker("page-a", { generation: 1, now: 80 }), null);
  assert.equal(operationHistory("page-a")[0].phase, "acknowledged");
});

test("without a connection a page's state is not known, unless it is closed, and no marker stays", () => {
  resetBrowserControl();
  recordOperationCue({ resourceId: "page-a", generation: 1, operation: {
    id: "op-1", action: "click", phase: "acknowledged", frame_id: "f", point: { x: 1, y: 1, width: 10, height: 10 } } });
  assert.equal(liveOperationMarker("page-a")?.id, "op-1");
  setBrowserConnection(false);
  clearMarkersOnDisconnect();
  assert.equal(displayedControlState(resource({ controlState: "paused" })), "unknown");
  assert.equal(displayedControlState(resource({ controlState: "closed" })), "closed");
  assert.equal(liveOperationMarker("page-a"), null);
  setBrowserConnection(true);
});
