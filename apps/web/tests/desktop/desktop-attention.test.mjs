import assert from "node:assert/strict";
import { registerHooks } from "node:module";
import test from "node:test";

// attention.ts reads the session store, the sidebar title helper and the
// preload bridge. Each is replaced by a small stand-in the test drives.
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
    if (specifier === "@/components/sidebar/sessions/helpers") {
      return { url: stub(`export const displayTitle = (c) => (c.title || "").trim();`), shortCircuit: true };
    }
    if (specifier === "@/lib/desktop/bridge/bridge-api") {
      return { url: stub(`export const desktopBridge = () => globalThis.window?.openprogramDesktop ?? null;`), shortCircuit: true };
    }
    if (specifier === "@/lib/interface-view/personal-cover") {
      return { url: stub(`export const withoutPersonal = (text) => globalThis.hiddenName ? text.replaceAll(globalThis.hiddenName, "•••") : text;`), shortCircuit: true };
    }
    if (specifier === "@/lib/i18n") {
      return { url: new URL("../../lib/i18n/index.ts", import.meta.url).href, shortCircuit: true };
    }
    return nextResolve(specifier, context);
  },
});

const notified = [];
const busy = [];
const waiting = [];
let openListener = null;
globalThis.window = {
  openprogramDesktop: {
    attention: {
      notify: (request) => notified.push(request),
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

test("a watched turn that completes notifies once, with the session title", () => {
  const opened = [];
  const stop = attention.startAttentionBridge((id) => opened.push(id));
  assert.deepEqual(busy, [false]);
  useSessionStore.setState({ runningTasks: { s1: { session_id: "s1", msg_id: "m", execution_id: "e1" } } });
  assert.deepEqual(busy, [false, true], "keep-awake follows the first running session");
  // The running-task clear may land before the terminal status frame.
  useSessionStore.setState({ runningTasks: {} });
  assert.deepEqual(busy, [false, true, false]);
  attention.reportExecutionStatus("e1", "s1", "completed");
  attention.reportExecutionStatus("e1", "s1", "completed");
  assert.equal(notified.length, 1);
  assert.equal(notified[0].title, "Fix the login bug");
  assert.equal(notified[0].sessionId, "s1");
  assert.equal(notified[0].key, "execution:e1:completed");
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

test("unwatched, cancelled and interrupted executions stay quiet", () => {
  const before = notified.length;
  attention.reportExecutionStatus("never-seen", "s1", "completed");
  const stop = attention.startAttentionBridge(() => {});
  useSessionStore.setState({ runningTasks: { s1: { session_id: "s1", msg_id: "m", execution_id: "e2" } } });
  attention.reportExecutionStatus("e2", "s1", "cancelled");
  attention.reportExecutionStatus("e2", "s1", "completed");
  assert.equal(notified.length, before, "after a Stop the same execution does not notify later");
  stop();
});

test("failed turns and questions carry what happened", () => {
  const stop = attention.startAttentionBridge(() => {});
  useSessionStore.setState({ runningTasks: { s1: { session_id: "s1", msg_id: "m", execution_id: "e3" } } });
  attention.reportExecutionStatus("e3", "s1", "failed");
  assert.equal(notified.at(-1).key, "execution:e3:failed");
  attention.reportAttention({ kind: "needs_input", sessionId: "s1", key: "question:q1", detail: "Deploy now?" });
  attention.reportAttention({ kind: "needs_input", sessionId: "s1", key: "question:q1", detail: "Deploy now?" });
  assert.equal(notified.at(-1).key, "question:q1");
  assert.match(notified.at(-1).body, /Deploy now\?/);
  assert.equal(notified.filter((n) => n.key === "question:q1").length, 1);
  attention.reportAttention({ kind: "system_access", sessionId: "unknown", key: "system-access:w1" });
  assert.equal(notified.at(-1).title, "OpenProgram", "a session without a loaded title falls back to the app name");
  stop();
});

test("a notification names nobody while personal information is hidden", () => {
  const stop = attention.startAttentionBridge(() => {});
  globalThis.hiddenName = "anna@example.com";
  attention.reportAttention({ kind: "needs_input", sessionId: "s1", key: "question:hidden", detail: "Send it to anna@example.com?" });
  delete globalThis.hiddenName;
  assert.match(notified.at(-1).body, /Send it to •••\?/);
  stop();
});

test("outside the desktop shell nothing is reported", () => {
  const saved = globalThis.window.openprogramDesktop;
  globalThis.window.openprogramDesktop = undefined;
  const before = notified.length;
  attention.reportAttention({ kind: "done", sessionId: "s1", key: "outside" });
  const stop = attention.startAttentionBridge(() => {});
  stop();
  assert.equal(notified.length, before);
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

test("an always-on report notifies with the Agent's name and the report title", () => {
  const before = notified.length;
  attention.reportAttention({ kind: "report", sessionId: "s1", key: "always-on-report:r1", title: "Scout", detail: "Found two broken links" });
  attention.reportAttention({ kind: "report", sessionId: "s1", key: "always-on-report:r1", title: "Scout", detail: "Found two broken links" });
  assert.equal(notified.length, before + 1, "a report notifies once");
  assert.equal(notified.at(-1).title, "Scout");
  assert.equal(notified.at(-1).body, "Found two broken links");
  assert.equal(notified.at(-1).sessionId, "s1");
});

test("a reminder notifies with its text even outside any conversation", () => {
  notified.length = 0;
  assert.equal(attention.reportAttention({ kind: "reminder", sessionId: "", key: "reminder:r1", title: "Reminder", detail: "Send the invoice" }), true);
  assert.equal(attention.reportAttention({ kind: "reminder", sessionId: "", key: "reminder:r1", title: "Reminder", detail: "Send the invoice" }), true,
    "a repeat still counts as shown, so the worker does not post it again");
  assert.equal(attention.reportAttention({ kind: "done", sessionId: "", key: "execution:x:completed" }), false);
  assert.deepEqual(notified, [{ key: "reminder:r1", title: "Reminder", body: "Send the invoice", sessionId: "", urgent: true }]);
});

test("an always-on report frame notifies unless the server says its kind does not", () => {
  const report = { id: "r1", session_id: "s1", title: "x", kind: "finding" };
  assert.equal(attention.reportNotifiesDesktop({ report }), true, "frames from before the rules notify");
  assert.equal(attention.reportNotifiesDesktop({ report, notify_desktop: false }), false);
  assert.equal(attention.reportNotifiesDesktop({ report, notify_desktop: true }), true);
  assert.equal(attention.reportNotifiesDesktop({ report, notify: { desktop: false, channels: true } }), false);
  assert.equal(attention.reportNotifiesDesktop({ report: { ...report, notify_desktop: false } }), false);
  assert.equal(attention.reportNotifiesDesktop(null), true);
});
