import assert from "node:assert/strict";
import { registerHooks } from "node:module";
import test from "node:test";

// attention.ts reads the session store and the preload bridge. Each is replaced by a small stand-in the test drives.
const stub = (source) => `data:text/javascript,${encodeURIComponent(source)}`;
const store = (state) => `(() => { const listeners = new Set(); let state = ${state}; return {
  getState: () => state,
  setState(patch) { state = { ...state, ...patch }; for (const l of listeners) l(state); },
  subscribe(l) { listeners.add(l); return () => listeners.delete(l); },
}; })()`;
registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === "@/lib/session-store") {
      return { url: stub(`export const useSessionStore = ${store(
        `{ runningTasks: {}, conversations: { s1: { title: "Fix the login bug" }, remote1: { title: "Remote build", machine_id: "gpu-box" } } }`)};`), shortCircuit: true };
    }
    if (specifier === "@/lib/session-store/conversation-views") {
      return { url: stub(`export const conversationTotals = (table) => ({
        attention: new Set(Object.keys(table).filter((id) => table[id].status === "needs_input")) });`), shortCircuit: true };
    }
    if (specifier === "@/lib/chat/run/app-activity") {
      return { url: stub(`export const useAppActivity = ${store("{ bySession: {} }")};`), shortCircuit: true };
    }
    if (specifier === "@/lib/chat/run/other-branch-runs") {
      return { url: stub(`export const useOtherBranchRuns = ${store("{ runs: {} }")};
        export const sessionsWithBranchRun = (runs) => Object.fromEntries(Object.values(runs).map((run) => [run.session_id, true]));`),
        shortCircuit: true };
    }
    if (specifier === "@/lib/chat/run/local-running") {
      return { url: new URL("../../lib/chat/run/local-running.ts", import.meta.url).href, shortCircuit: true };
    }
    if (specifier === "@/lib/machines/machine-form") {
      return { url: new URL("../../lib/machines/machine-form.ts", import.meta.url).href, shortCircuit: true };
    }
    if (specifier === "@/lib/desktop/bridge/bridge-api") {
      return { url: stub(`export const desktopBridge = () => globalThis.window?.openprogramDesktop ?? null;`), shortCircuit: true };
    }
    return nextResolve(specifier, context);
  },
});

const busy = [];
const waiting = [];
let openListener = null;
globalThis.window = {
  openprogramDesktop: {
    attention: {
      reportBusy: (value) => busy.push(value),
      reportWaiting: (count) => waiting.push(count),
      onOpenSession: (cb) => { openListener = cb; return () => { openListener = null; }; },
    },
  },
};

const { useSessionStore } = await import("@/lib/session-store");
const { useAppActivity } = await import("@/lib/chat/run/app-activity");
const { useOtherBranchRuns } = await import("@/lib/chat/run/other-branch-runs");
const attention = await import("../../lib/desktop/attention.ts");

test("keep-awake follows the running session, and a clicked notification opens its session", () => {
  const opened = [];
  const stop = attention.startAttentionBridge((id) => opened.push(id));
  assert.deepEqual(busy, [false]);
  useSessionStore.setState({ runningTasks: { s1: { session_id: "s1", msg_id: "m", execution_id: "e1" } } });
  assert.deepEqual(busy, [false, true], "keep-awake follows the first running session");
  useSessionStore.setState({ runningTasks: {} });
  assert.deepEqual(busy, [false, true, false]);
  openListener("s1");
  assert.deepEqual(opened, ["s1"], "a clicked notification opens its session");
  stop();
  assert.equal(openListener, null);
});

test("a run on another local branch keeps busy, while synced external-app activity and remote machines do not", () => {
  const stop = attention.startAttentionBridge(() => {});
  busy.length = 0;
  useOtherBranchRuns.setState({ runs: { r1: { session_id: "s1" } } });
  useOtherBranchRuns.setState({ runs: {} });
  // Synced sessions running in external apps (Claude, Codex, Antigravity, Cursor, Hermes)
  // run independently and must not mark OpenProgram busy or block updates.
  useAppActivity.setState({ bySession: { ext1: { state: "thinking", app: "Antigravity" } } });
  useAppActivity.setState({ bySession: {} });
  // Remote-machine runs happen on that remote worker, not this computer's worker.
  useSessionStore.setState({ runningTasks: { remote1: { session_id: "remote1", msg_id: "m-remote" } } });
  useSessionStore.setState({ runningTasks: {} });
  useOtherBranchRuns.setState({ runs: { r2: { session_id: "remote1" } } });
  useOtherBranchRuns.setState({ runs: {} });
  assert.deepEqual(busy, [true, false]);
  stop();
});

test("outside the desktop shell nothing is reported", () => {
  const saved = globalThis.window.openprogramDesktop;
  globalThis.window.openprogramDesktop = undefined;
  const before = busy.length;
  const stop = attention.startAttentionBridge(() => {});
  stop();
  assert.equal(busy.length, before);
  globalThis.window.openprogramDesktop = saved;
});

test("the number of chats that wait for the user is reported when it changes", () => {
  const before = useSessionStore.getState().conversations;
  waiting.length = 0;
  const stop = attention.startAttentionBridge(() => {});
  useSessionStore.setState({ conversations: { ...before, w1: { status: "needs_input" }, w2: { status: "needs_input" } } });
  useSessionStore.setState({ runningTasks: {} });
  useSessionStore.setState({ conversations: { ...before, w1: { status: "needs_input" } } });
  stop();
  assert.deepEqual(waiting, [2, 1, 0]);
  useSessionStore.setState({ conversations: before });
});
