import assert from "node:assert/strict";
import test from "node:test";
import { installLoader } from "../_support/load.mjs";
import { installDom } from "../_support/dom.mjs";

installLoader();
installDom({ pathname: "/chat" });

const { useSessionStore } = await import("../../lib/session-store/index.ts");

test("a session load after the terminal frame doesn't mark the finished execution running again", () => {
  const store = useSessionStore.getState();
  store.setRunningTaskFor("s1", { session_id: "s1", msg_id: "m1", execution_id: "e1" });
  assert.ok(store.acceptExecutionUpdate("e1", 5, "completed", "s1", []));
  useSessionStore.getState().setRunningTaskFor("s1", null);
  // The server still holds the session for a moment and reports e1 running.
  useSessionStore.getState().setRunningTaskFor("s1", { session_id: "s1", msg_id: "m1", execution_id: "e1" });
  assert.equal(useSessionStore.getState().runningTasks.s1, undefined);
  // A new execution in the same session still runs.
  useSessionStore.getState().setRunningTaskFor("s1", { session_id: "s1", msg_id: "m2", execution_id: "e2" });
  assert.equal(useSessionStore.getState().runningTasks.s1?.execution_id, "e2");
});
