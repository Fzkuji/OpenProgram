import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { registerHooks } from "node:module";
import test, { after } from "node:test";
import { fileURLToPath } from "node:url";

import { parseHTML } from "linkedom";

const webRoot = new URL("../../../", import.meta.url);
registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.endsWith(".module.css")) {
      return {
        url: "data:text/javascript,export default {}",
        shortCircuit: true,
      };
    }
    const resolveBase = specifier.startsWith("@/")
      ? new URL(specifier.slice(2), webRoot).href
      : specifier.startsWith(".") && !/\.[a-z]+$/i.test(specifier)
        ? new URL(specifier, context.parentURL).href
        : null;
    if (resolveBase) {
      for (const suffix of [".ts", ".tsx", "/index.ts", "/index.tsx"]) {
        const url = `${resolveBase}${suffix}`;
        if (existsSync(fileURLToPath(url))) {
          return { url, shortCircuit: true };
        }
      }
    }
    return nextResolve(specifier, context);
  },
});

const parsed = parseHTML(
  '<!doctype html><html><body><div id="root"></div></body></html>',
);
globalThis.window = parsed.window;
globalThis.document = parsed.document;
globalThis.Event = parsed.window.Event;
globalThis.CustomEvent = parsed.window.CustomEvent;
globalThis.localStorage = {
  getItem() { return null; },
  setItem() {},
  removeItem() {},
};
globalThis.WebSocket = { OPEN: 1 };
globalThis.IS_REACT_ACT_ENVIRONMENT = true;
Object.defineProperty(window, "location", {
  value: { pathname: "/chat" },
  configurable: true,
});
window.matchMedia = () => ({
  matches: false,
  addEventListener() {},
  removeEventListener() {},
});
globalThis.history = {
  pushState() {},
  replaceState() {},
};

globalThis.fetch = async () => ({ ok: true, status: 200, async json() { return {}; } });

const { runtimeState, setSocket } = await import("../../../lib/runtime-bridge/state.ts");
setSocket({ readyState: WebSocket.OPEN, send() {} });
const { disposeSessionLoads } = await import("../../../lib/runtime-bridge/session/session-load.ts");
after(() => disposeSessionLoads(runtimeState.ws));

const { useSessionStore, selectRow } = await import("../../../lib/session-store/index.ts");
const { transcriptRows } = await import("../../_support/transcript-rows.mjs");
const rows = transcriptRows(useSessionStore, selectRow);
const { handleRunningTask, handleRunningTaskClear } = await import(
  "../../../lib/runtime-bridge/session/chat-handlers.ts"
);

test("a restored reply anchor stays separate from the canonical execution", async () => {
  const { restoreForegroundExecutionTask } = await import(
    "../../../lib/runtime-bridge/session/chat-handlers.ts"
  );
  const sid = "stand-in-session";
  rows.putRows(sid, [
    { id: "p1", role: "user", rowKind: "user", content: "D", status: "done" },
    { id: "p1_reply", role: "assistant", rowKind: "assistant", content: "", status: "done" },
  ]);
  // A restored reply can render before it is possible to name the execution.
  handleRunningTask({ session_id: sid, msg_id: "p1", reply_id: "p1_reply" });
  assert.equal(useSessionStore.getState().runningTasks[sid].reply_id, "p1_reply");
  assert.equal(useSessionStore.getState().runningTasks[sid].execution_id, undefined);
  restoreForegroundExecutionTask(
    { session_id: sid, msg_id: "p1", execution_id: "exec_p1", status_version: 7 },
    { session_id: sid, execution_id: "exec_p1", status: "running" },
  );
  const task = useSessionStore.getState().runningTasks[sid];
  assert.equal(task.execution_id, "exec_p1");
  assert.equal(task.status_version, 7);

  // Another turn's execution still cannot take the slot.
  restoreForegroundExecutionTask(
    { session_id: sid, msg_id: "p0", execution_id: "exec_p0", status_version: 9 },
    { session_id: sid, execution_id: "exec_p0", status: "running" },
  );
  assert.equal(useSessionStore.getState().runningTasks[sid].execution_id, "exec_p1");

  // Once this turn has ended, the next turn takes the slot, with no clear in between.
  useSessionStore.getState().acceptExecutionUpdate("exec_p1", 8, "completed", sid, ["p1"]);
  restoreForegroundExecutionTask(
    { session_id: sid, msg_id: "p2", execution_id: "exec_p2", status_version: 1 },
    { session_id: sid, execution_id: "exec_p2", status: "running" },
  );
  assert.equal(useSessionStore.getState().runningTasks[sid].execution_id, "exec_p2");
});

test("a turn on a branch that is not selected does not take the pane's run slot", async () => {
  const { restoreForegroundExecutionTask } = await import(
    "../../../lib/runtime-bridge/session/chat-handlers.ts"
  );
  const sid = "side-branch-session";
  rows.putRows(sid, [
    { id: "a1", role: "user", rowKind: "user", content: "A", status: "done" },
    { id: "a1_reply", role: "assistant", rowKind: "assistant", content: "done", status: "done" },
  ]);
  // The selected branch is idle; another branch's turn starts.
  restoreForegroundExecutionTask(
    { session_id: sid, msg_id: "b1", execution_id: "exec_b1", status_version: 3, branch_id: "branch_b", side_branch: true },
    { session_id: sid, execution_id: "exec_b1", status: "running" },
  );
  assert.equal(useSessionStore.getState().runningTasks[sid], undefined);

  // The selected branch's own turn still takes the slot beside it.
  restoreForegroundExecutionTask(
    { session_id: sid, msg_id: "a2", execution_id: "exec_a2", status_version: 3, branch_id: "branch_a", side_branch: false },
    { session_id: sid, execution_id: "exec_a2", status: "running" },
  );
  assert.equal(useSessionStore.getState().runningTasks[sid].execution_id, "exec_a2");
  restoreForegroundExecutionTask(
    { session_id: sid, msg_id: "b2", execution_id: "exec_b2", status_version: 4, branch_id: "branch_b", side_branch: true },
    { session_id: sid, execution_id: "exec_b2", status: "running" },
  );
  assert.equal(useSessionStore.getState().runningTasks[sid].execution_id, "exec_a2");
});

test("an unsequenced foreground projection cannot steal another execution's controls", async () => {
  const { restoreForegroundExecutionTask } = await import("../../../lib/runtime-bridge/session/chat-handlers.ts");
  for (const incoming of ["same", "other"]) {
    const sid = "owner-" + incoming;
    const current = { session_id: sid, msg_id: "same", execution_id: "new", status_version: 1 };
    handleRunningTask(current);
    restoreForegroundExecutionTask(
      { session_id: sid, msg_id: incoming, execution_id: "older", status_version: 10 },
      { session_id: sid, execution_id: "older", status: "running" },
    );
    assert.equal(useSessionStore.getState().runningTasks[sid]?.execution_id, "new");
  }
});

test("a replacement message never inherits the previous execution identity or version", () => {
  const sid = "next-reservation";
  handleRunningTask({ session_id: sid, msg_id: "prior", execution_id: "old", status_version: 9 });
  handleRunningTask({ session_id: sid, msg_id: "next", reply_id: "next-reply" });
  const next = useSessionStore.getState().runningTasks[sid];
  assert.equal(next.msg_id, "next");
  assert.equal(next.execution_id, undefined);
  assert.equal(next.status_version, undefined);
});

test("a terminal task cannot idle an unrelated live owner or revive the session", () => {
  const sid = "terminal-already-seen";
  const old = { session_id: sid, msg_id: "done", execution_id: "finished-owner", status_version: 4 };
  useSessionStore.getState().acceptExecutionUpdate(old.execution_id, 3, "completed", sid);
  handleRunningTask({ session_id: sid, msg_id: "new", execution_id: "current" });
  useSessionStore.getState().setRunningTaskFor(sid, old);
  assert.equal(useSessionStore.getState().runningTasks[sid]?.execution_id, "current");
  handleRunningTask(old);
  assert.equal(useSessionStore.getState().runningTasks[sid]?.execution_id, "current");
});

test("partial run frames keep the bound operation, execution and message", async () => {
  const sid = "keep-id";
  const current = {
    session_id: sid, msg_id: "user", execution_id: "exec", status_version: 8,
    op_id: "op", op_kind: "retry", reply_id: "reply", client_request_id: "request",
  };
  handleRunningTask(current);
  handleRunningTask({ session_id: sid, msg_id: "user", status_version: 3 });
  handleRunningTask({ session_id: sid, execution_id: "exec", status_version: 5 });
  const actual = useSessionStore.getState().runningTasks[sid];
  for (const [key, value] of Object.entries(current)) assert.equal(actual[key], value, key);
  const { reconcileAfterSessionLoad } = await import("../../../lib/chat/send/send-queue.ts");
  reconcileAfterSessionLoad(sid, true, { execution_id: "exec", status_version: 12 });
  assert.equal(useSessionStore.getState().runningTasks[sid]?.status_version, 12);
});

test("a loaded reservation acquires its real execution or yields to a new message", async () => {
  const { reconcileAfterSessionLoad } = await import("../../../lib/chat/send/send-queue.ts");
  const sid = "upgrade-reservation";
  handleRunningTask({ session_id: sid, msg_id: "user", reply_id: "reply" });
  reconcileAfterSessionLoad(sid, true, { msg_id: "user", execution_id: "assigned", status_version: 1 });
  assert.equal(useSessionStore.getState().runningTasks[sid]?.execution_id, "assigned");
  assert.equal(useSessionStore.getState().runningTasks[sid]?.reply_id, "reply");
  reconcileAfterSessionLoad(sid, true, { msg_id: "new" });
  assert.equal(useSessionStore.getState().runningTasks[sid]?.msg_id, "new");
  assert.equal(useSessionStore.getState().runningTasks[sid]?.execution_id, undefined);
});
