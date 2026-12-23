import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { registerHooks } from "node:module";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { parseHTML } from "linkedom";

const webRoot = new URL("../../../", import.meta.url);
registerHooks({
  resolve(specifier, context, nextResolve) {
    const base = specifier.startsWith("@/")
      ? new URL(specifier.slice(2), webRoot).href
      : specifier.startsWith(".") && !/\.[a-z]+$/i.test(specifier) ? new URL(specifier, context.parentURL).href : null;
    if (base) {
      for (const suffix of [".ts", ".tsx", "/index.ts", "/index.tsx"]) {
        if (existsSync(fileURLToPath(base + suffix))) return { url: base + suffix, shortCircuit: true };
      }
    }
    return nextResolve(specifier, context);
  },
});
const { window } = parseHTML("<!doctype html><html><body></body></html>");
Object.assign(globalThis, { window, document: window.document, Event: window.Event, CustomEvent: window.CustomEvent });
globalThis.localStorage = { getItem() { return null; }, setItem() {}, removeItem() {} };
window.location = { pathname: "/chat", hash: "", search: "" };
window.history = { replaceState() {}, pushState() {} };

const { useSessionStore } = await import("../../../lib/session-store/index.ts");
const { dispatchChanged } = await import("../../../lib/net/ws/changes.ts");
const { activityReadIsFresh, activityReadStart, onRunMoves, openExecutionsKey, forgetActivityReads, lastActivityRead, rememberActivityRead } = await import("../../../lib/execution/activity-reads.ts");

test("a kept read stops being fresh when the Worker says the runs changed, but stays on screen", () => {
  useSessionStore.setState({ wsStatus: "open" });
  try {
    rememberActivityRead("runs", "session", { runs: ["a"] }, activityReadStart("session"));
    assert.equal(activityReadIsFresh("runs", "session"), true);
    dispatchChanged("runs", ["session"]);
    assert.equal(activityReadIsFresh("runs", "session"), false);
    assert.deepEqual(lastActivityRead("runs", "session"), { runs: ["a"] });
  } finally { forgetActivityReads(); }
});

const capabilities = { fork: false, pause: true, safe_point_kinds: [] };
const runOf = (extra = {}) => ({ execution_id: "run", session_id: "session", status: "running", reason_code: null, current_attempt_id: "a1", status_version: 3, capabilities, ...extra });
const move = (execution, extra = {}) => window.dispatchEvent(new window.CustomEvent("op:execution-update", { detail: { execution: { ...execution, capabilities: { pause: true, fork: false, safe_point_kinds: [] } }, conversations: ["session", "caller"], ...extra } })); // the Worker's frame orders them otherwise than its list

test("a move makes old only what was read of the conversations it names", () => {
  useSessionStore.setState({ wsStatus: "open" });
  try {
    for (const id of ["session", "caller", "other"]) rememberActivityRead("roster", id, {}, activityReadStart(id));
    move(runOf());
    assert.deepEqual(["session", "caller", "other"].map(id => activityReadIsFresh("roster", id)), [false, false, true]);
    window.dispatchEvent(new window.CustomEvent("op:job-status", { detail: { job_id: "j" } }));
    assert.equal(activityReadIsFresh("roster", "other"), false, "a frame that names no conversation may be of any");
  } finally { forgetActivityReads(); }
});

test("a reader hears its own conversation's moves, and which are only a step", () => {
  const heard = [], elsewhere = [];
  const stops = [onRunMoves("session", step => heard.push(step && { at: step.execution.status_version, calls: step.openCalls })), onRunMoves("other", step => elsewhere.push(step))];
  try {
    move(runOf({ status_version: 4 }));
    rememberActivityRead("executions", openExecutionsKey("session"), { snapshots: { run: runOf() } }, activityReadStart("session"));
    move(runOf({ status_version: 5 }), { open_calls: ["c1"] });
    move(runOf({ status_version: 6, status: "paused" }));
    move(runOf({ status_version: 7, execution_id: "new" }));
    move(runOf({ status_version: 8 }), { conversations: undefined });
    assert.deepEqual(heard, [null, { at: 5, calls: ["c1"] }, null, null, null]);
    assert.deepEqual(elsewhere, [null]);
  } finally { stops.forEach(stop => stop()); forgetActivityReads(); }
});
