import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import test from "node:test";
import { fileURLToPath } from "node:url";
import ts from "typescript";
import { parseHTML } from "linkedom";

const webRoot = new URL("../../../", import.meta.url);
registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.endsWith(".module.css")) {
      return { url: "data:text/javascript,export default {}", shortCircuit: true };
    }
    if (specifier === "@/lib/agents/pending-inbox") {
      // The cross-conversation inbox reads through React Query; nothing waits here.
      return { url: "data:text/javascript,export const usePendingInbox = () => ({ items: [], loaded: true }); export const pendingInOrder = (items) => items; export const openPendingItem = () => {};", shortCircuit: true };
    }
    if (specifier === "@/components/agents/agent-avatar") {
      return { url: "data:text/javascript,export const AgentAvatarById = () => null; export const useConversationAgentShape = () => 'cloud'", shortCircuit: true };
    }
    // Pages this file never opens.
    const page = { "./program-page": "ProgramPage", "./command-page": "CommandPage", "./scheduled-task-page": "ScheduledTaskPage", "./open-work-page": "OpenWorkPage", "./task-runs-page": "TaskRunsPage" }[specifier];
    if (page) return { url: `data:text/javascript,export const ${page} = () => null`, shortCircuit: true };
    if (specifier === "./always-on-row") return { url: "data:text/javascript,export const AlwaysOnRow = () => null; export const ReportInside = () => null; export const reportForRun = () => false; export const reportNameForRun = () => null", shortCircuit: true };
    const base = specifier.startsWith("@/")
      ? new URL(specifier.slice(2), webRoot).href
      : specifier.startsWith(".") && !/\.[a-z]+$/i.test(specifier)
        ? new URL(specifier, context.parentURL).href : null;
    if (base) {
      for (const suffix of [".ts", ".tsx", "/index.ts", "/index.tsx"]) {
        if (existsSync(fileURLToPath(base + suffix))) {
          return { url: base + suffix, shortCircuit: true };
        }
      }
    }
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    if (url.endsWith(".tsx")) {
      return {
        format: "module", shortCircuit: true,
        source: ts.transpileModule(readFileSync(fileURLToPath(url), "utf8"), {
          compilerOptions: { jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
        }).outputText,
      };
    }
    return nextLoad(url, context);
  },
});
const { window } = parseHTML("<!doctype html><html><body></body></html>");
globalThis.window = window;
globalThis.document = window.document;
globalThis.Event = window.Event;
globalThis.CustomEvent = window.CustomEvent;
// Text assertions select a browser preference, independent of the host OS.
globalThis.localStorage = { getItem(key) { return key === "agentic_locale" ? "en" : null; }, setItem() {}, removeItem() {} };
globalThis.IS_REACT_ACT_ENVIRONMENT = true;
globalThis.requestAnimationFrame = (callback) => setTimeout(() => callback(0), 0);
globalThis.cancelAnimationFrame = clearTimeout;
window.location = { pathname: "/chat", hash: "", search: "" };
window.history = { replaceState() {}, pushState() {} };
window.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
let respond;
globalThis.fetch = (...args) => respond(...args);
const { act, createElement } = await import("react");
const { createRoot } = await import("react-dom/client");
const { RunningPanel } = await import("../../../components/right-sidebar/running/running-panel.tsx");
const { MessageList } = await import("../../../components/chat/messages/list/message-list.tsx");
const { QueryClient, QueryClientProvider } = await import("@tanstack/react-query");
const { useSessionStore } = await import("../../../lib/session-store/index.ts");

async function connected(t) {
  const { getSocket, setSocket, showConnection } = await import("../../../lib/net/ws/socket.ts");
  const previous = getSocket();
  t.after(() => { setSocket(previous ?? null); showConnection(); });
  setSocket({ readyState: WebSocket.OPEN, send() {} });
  showConnection();
  assert.equal(useSessionStore.getState().wsStatus, "open");
  return () => { setSocket(null); showConnection(); };
}

function response(payload, status = 200) {
  return { ok: status === 200, status, async json() { return payload; }, async text() { return JSON.stringify(payload); } };
}
async function mount(Component, props, check) {
  const host = document.createElement("div");
  document.body.append(host);
  const root = createRoot(host);
  try {
    await act(async () => { root.render(createElement(Component, props)); });
    await check(host, root);
  } finally {
    await act(async () => root.unmount());
    host.remove();
  }
}
test("activity never overlaps polls for the same resource and aborts on unmount", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const requests = [];
  respond = async (url, init) => {
    requests.push({ url: String(url), signal: init.signal });
    return new Promise(() => {});
  };
  await mount(RunningPanel, { sessionId: "session-one", active: true }, async (host) => {
    await act(async () => {
      t.mock.timers.tick(3100);
      window.dispatchEvent(new Event("online"));
      window.dispatchEvent(new Event("online"));
      // An execution event invalidates the pending resource without
      // overlapping reads or requiring a manual refresh control.
      window.dispatchEvent(new Event("op:execution-update"));
      assert.equal(host.querySelector('button[aria-label="Refresh activity"]'), null);
    });
    // Executions, programs, the conversation's own work (always-on, open
    // work, scheduled tasks), the agents' roster and the chart's runs:
    // one read each.
    assert.equal(requests.length, 5);
    assert.ok(requests.some(request => request.url.includes("/activity/runs")));
    assert.ok(requests.some(request => request.url.endsWith("/api/session/session-one/activity/roster")));
    assert.ok(requests.some(request => request.url.endsWith("/api/sessions/session-one/work")));
    assert.equal(new Set(requests.map(request => request.url)).size, requests.length);
  });
  assert.ok(requests.every(request => request.signal.aborted));
});

test("runs that cannot be read stay quiet and are read again behind the main agent", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const warn = t.mock.method(console, "warn", () => {});
  let reads = 0;
  respond = async (url) => {
    if (String(url).includes("/executions?")) reads++;
    return response({ error: "denied" }, 403);
  };
  await mount(RunningPanel, { sessionId: "session-one", active: true }, async (host) => {
    // Nothing read yet: the main agent is listed, with no loading text.
    assert.match(host.textContent, /Main agent/);
    assert.doesNotMatch(host.textContent, /Could not read|unavailable|Retrying|Loading/);
    await act(async () => { await Promise.resolve(); });
    const first = reads;
    for (let second = 0; second < 30; second++) await act(async () => { t.mock.timers.tick(1000); await Promise.resolve(); });
    assert.match(host.textContent, /Main agent/);
    assert.doesNotMatch(host.textContent, /Could not read|unavailable|Retry|Loading|Updating|saved records/);
    assert.equal(host.querySelectorAll("[role=alert]").length, 0);
    assert.ok(reads > first, "a failed read is tried again");
    assert.ok(warn.mock.callCount() > 0, "the failure goes to the console");
  });
});

test("a conversation's last read draws at once, and a fresh one is not read again", async (t) => {
  const { useExecutionDebugger } = await import("../../../lib/execution/use-execution-debugger.ts");
  const { forgetActivityReads } = await import("../../../lib/execution/activity-reads.ts");
  forgetActivityReads();
  const disconnect = await connected(t);
  const Probe = () => {
    const state = useExecutionDebugger(true, "session-read", { inspect: false });
    return createElement("p", null, `runs:${state.executions.length} read:${state.fetchedAt ? "yes" : "no"}`);
  };
  const requests = [];
  const snapshot = { execution_id: "run", session_id: "session-read", status: "completed", updated_at: 1, event_sequence: 0 };
  respond = async (url) => {
    requests.push(String(url));
    return response({ items: [{ kind: "execution", id: "run", execution_id: "run", session_id: "session-read", status: "completed", started_at: 1, snapshot }], total: 1, now: 2 });
  };
  await mount(Probe, {}, async (host) => {
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)); });
    assert.equal(host.textContent, "runs:1 read:yes");
  });
  assert.equal(requests.length, 1);
  // Coming back: the last read is there in the first frame, and nothing
  // moved since, so it is not read again.
  respond = async (url) => { requests.push(String(url)); return new Promise(() => {}); };
  await mount(Probe, {}, async (host) => {
    assert.equal(host.textContent, "runs:1 read:yes");
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)); });
    assert.equal(requests.length, 1);
    // A run moved: the list is read again, with the old rows still drawn.
    await act(async () => { window.dispatchEvent(new Event("op:execution-update")); });
    assert.equal(requests.length, 2);
    assert.equal(host.textContent, "runs:1 read:yes");
  });
  // A move while away makes the kept read stale: entry reads again.
  await mount(Probe, {}, async () => {
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)); });
    assert.equal(requests.length, 3);
  });
  disconnect();
  assert.equal(useSessionStore.getState().wsStatus, "closed");
});

test("leaving the inspector retires even a list whose transport ignores cancellation", async () => {
  const { useExecutionDebugger } = await import("../../../lib/execution/use-execution-debugger.ts");
  const calls = [];
  const late = Promise.withResolvers();
  const snapshot = { execution_id: "run", session_id: "inspector-old", updated_at: 1, event_sequence: 0 };
  respond = async (url, { signal }) => {
    calls.push({ url: String(url), signal });
    if (calls.length === 1) return late.promise;
    return response({ events: [], snapshot, checkpoints: [], waits: [], drafts: [] });
  };
  const Probe = () => { useExecutionDebugger(true, snapshot.session_id); return null; };
  await mount(Probe, {}, () => assert.equal(calls.length, 1));
  assert.ok(calls[0].signal.aborted);
  late.resolve(response({ items: [{ snapshot }] }));
  await new Promise(setImmediate);
  assert.deepEqual(calls.slice(1).map(c => c.url), []);
});

test("a late inspection cannot replace a newer record on return", async () => {
  const { useExecutionDebugger } = await import("../../../lib/execution/use-execution-debugger.ts");
  const snapshot = { execution_id: "run", session_id: "inspector-return", updated_at: 1, event_sequence: 1 };
  const Probe = () => {
    const state = useExecutionDebugger(true, snapshot.session_id);
    return createElement("p", null, state.events.map(event => event.message).join(""));
  };
  const late = Promise.withResolvers();
  const events = message => response({ snapshot, events: [{ message }] });
  let eventReads = 0;
  respond = async url => {
    const path = new URL(String(url), "http://localhost").pathname;
    if (path.endsWith("/executions")) return response({ items: [{ snapshot }] });
    if (path.endsWith("/events")) return ++eventReads === 1 ? late.promise : events("new");
    return response({ snapshot, checkpoints: [], waits: [], drafts: [] });
  };
  await mount(Probe, {}, () => assert.equal(eventReads, 1));
  await mount(Probe, {}, host => assert.equal(host.textContent, "new"));
  late.resolve(events("old"));
  await new Promise(setImmediate);
  respond = () => new Promise(() => {});
  await mount(Probe, {}, host => assert.equal(host.textContent, "new"));
});

test("an open program is asked for together with the list, not after it", async () => {
  const { useManagedProcesses } = await import("../../../lib/execution/use-managed-processes.ts");
  const requests = [];
  // Neither read answers: the program must not wait for the list.
  respond = async (url) => { requests.push(String(url)); return new Promise(() => {}); };
  const Probe = () => { useManagedProcesses(true, "session-program", "proc-1"); return null; };
  await mount(Probe, {}, async () => {
    await act(async () => { await Promise.resolve(); });
    assert.ok(requests.some(url => url.endsWith("/api/session/session-program/processes")));
    assert.ok(requests.some(url => url.includes("/api/process/proc-1")));
  });
});

test("programs are read again when the Worker says the records changed, never on a timer", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const { useManagedProcesses } = await import("../../../lib/execution/use-managed-processes.ts");
  const { dispatchChanged } = await import("../../../lib/net/ws/changes.ts");
  let reads = 0;
  respond = async (url) => {
    if (String(url).endsWith("/api/session/session-quiet/processes")) reads++;
    return response({ items: [], calls: [], now: 1 });
  };
  const Probe = () => { useManagedProcesses(true, "session-quiet", null); return null; };
  await mount(Probe, {}, async () => {
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    assert.equal(reads, 1);
    for (let second = 0; second < 30; second++) await act(async () => { t.mock.timers.tick(1000); await Promise.resolve(); });
    assert.equal(reads, 1, "nothing is read on a timer");
    await act(async () => { dispatchChanged("processes", null); await Promise.resolve(); await Promise.resolve(); });
    assert.equal(reads, 2);
  });
});

test("Activity reads what is open, and asks again when a branch has had a reply, keeping who is on it meanwhile", async (t) => {
  const { useExecutionDebugger } = await import("../../../lib/execution/use-execution-debugger.ts");
  const { forgetActivityReads } = await import("../../../lib/execution/activity-reads.ts");
  forgetActivityReads();
  await connected(t);
  const Probe = ({ heads }) => {
    const state = useExecutionDebugger(true, "session-branches", { inspect: false, branches: [{ key: "b1", heads }, { key: "b2", heads: ["other"] }] });
    return createElement("p", null, state.executions.map(item => `${item.execution_id}:${item.branches.join("+")}`).join(" "));
  };
  const asked = [];
  const answer = url => {
    const query = new URL(String(url), "http://x").searchParams;
    asked.push([query.get("limit"), query.getAll("head")]);
    const snapshot = { execution_id: "run", session_id: "session-branches", status: "running", updated_at: 1, event_sequence: 0 };
    return response({ items: [{ kind: "execution", id: "run", execution_id: "run", session_id: "session-branches", status: "running", started_at: 1, sub_agents: [], heads: [query.getAll("head")[0]], snapshot }], total: 900, now: 2 });
  };
  respond = async url => answer(url);
  await mount(Probe, { heads: ["m1", "wake"] }, async (host, root) => {
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)); });
    assert.equal(host.textContent, "run:b1");
    assert.deepEqual(asked, [["0", ["m1,wake", "other"]]]);
    // The branch's last message moved: what was read still names the branch while the new read is out.
    let release;
    respond = url => new Promise(resolve => { release = () => resolve(answer(url)); });
    await act(async () => { root.render(createElement(Probe, { heads: ["m2", "wake"] })); });
    assert.equal(host.textContent, "run:b1");
    await act(async () => { release(); await new Promise(resolve => setTimeout(resolve, 0)); });
    assert.equal(host.textContent, "run:b1");
    assert.deepEqual(asked.at(-1), ["0", ["m2,wake", "other"]]);
    // Drawn again with the same branches, it reads nothing.
    await act(async () => { root.render(createElement(Probe, { heads: ["m2", "wake"] })); });
    assert.equal(asked.length, 2);
  });
});

test("the inspector lists the newest executions, the one asked for wherever it is, and more on request", async () => {
  const { useExecutionDebugger } = await import("../../../lib/execution/use-execution-debugger.ts");
  const lists = [];
  respond = async (url) => {
    const { pathname, searchParams } = new URL(String(url), "http://x");
    const snapshotOf = id => ({ execution_id: id, session_id: "session-inspect", status: "completed", updated_at: Number(id.slice(1)), event_sequence: 0 });
    if (pathname.endsWith("/executions")) {
      const limit = Number(searchParams.get("limit")), named = searchParams.getAll("execution_id");
      lists.push([limit, named]);
      const ids = [...new Set([...Array.from({ length: limit }, (_, index) => `e${120 - index}`), ...named])];
      return response({ items: ids.map(id => ({ kind: "execution", id, execution_id: id, number: Number(id.slice(1)), started_at: Number(id.slice(1)), snapshot: snapshotOf(id) })), total: 120, now: 1 });
    }
    if (pathname.endsWith("/events")) return response({ events: [], snapshot: snapshotOf(pathname.split("/").at(-2)) });
    return response({ snapshot: snapshotOf("e7"), checkpoints: [], waits: [], drafts: [] });
  };
  let state;
  const Probe = () => { state = useExecutionDebugger(true, "session-inspect", { requestedExecutionId: "e7" }); return null; };
  const landed = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 5)); });
  await mount(Probe, {}, async () => {
    await landed();
    assert.deepEqual(lists, [[50, ["e7"]]]);
    assert.equal(state.executions.length, 51);
    assert.equal(state.total, 120);
    assert.equal(state.selectedExecutionId, "e7");
    assert.equal(state.execution("e7").number, 7);
    assert.equal(state.execution("e8"), null);
    await act(async () => state.showEarlier());
    await landed();
    assert.equal(lists.at(-1)[0], 100);
    assert.equal(state.executions.length, 101);
  });
});

test("an open program keeps its record after it ended and left the list, and is gone only when the conversation has none", async () => {
  const { useManagedProcesses } = await import("../../../lib/execution/use-managed-processes.ts");
  const { dispatchChanged } = await import("../../../lib/net/ws/changes.ts");
  let program = { status: "running" }, seen = [];
  respond = async (url) => String(url).includes("/api/process/")
    ? program ? response({ process: { id: "p", ...program }, from: 0, next: 0, end: 4, open: "tail", segments: [] }) : response({ error: "not_found" }, 404)
    : response({ items: program?.status === "running" ? [{ id: "p", ...program }] : [], calls: [], now: 1 });
  const Probe = () => {
    const state = useManagedProcesses(true, "session-ended", "p");
    seen.push([state.items.length, state.detail?.process.status ?? null]);
    return null;
  };
  const landed = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 5)); });
  await mount(Probe, {}, async () => {
    await landed();
    assert.deepEqual(seen.at(-1), [1, "running"]);
    program = { status: "exited", exit_code: 0 }; seen = [];
    await act(async () => { dispatchChanged("processes", null); });
    await landed();
    assert.deepEqual(seen.at(-1), [0, "exited"]);
    // It never left the list before its outcome was there to show.
    assert.ok(seen.every(([listed, status]) => listed === 1 || status === "exited"));
    program = null;
    await act(async () => { dispatchChanged("processes", null); });
    await landed();
    assert.deepEqual(seen.at(-1), [0, null]);
  });
});

test("an open program is asked only for the output after what is held", async () => {
  const { useManagedProcesses } = await import("../../../lib/execution/use-managed-processes.ts");
  const { terminalText } = await import("../../../lib/execution/program-output.ts");
  const { dispatchChanged } = await import("../../../lib/net/ws/changes.ts");
  const asked = [];
  let answer = { from: 0, next: 6, end: 10, open: " 10%", segments: [{ at: 0, end: 6, text: "start\n" }] }, detail = null;
  respond = async (url) => {
    if (!String(url).includes("/api/process/")) return response({ items: [], calls: [], now: 1 });
    asked.push(new URL(String(url), "http://worker").searchParams.get("from"));
    return response({ process: { id: "p", status: "running" }, ...answer });
  };
  const Probe = () => { detail = useManagedProcesses(true, "session-output", "p").detail; return null; };
  const landed = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 5)); });
  const shown = () => terminalText(detail.output).replace("\x1b7", "");
  await mount(Probe, {}, async () => {
    await landed();
    assert.equal(shown(), "start\n 10%");
    answer = { from: 6, next: 11, end: 14, open: "end", segments: [{ at: 6, end: 11, text: "100%\n" }] };
    await act(async () => { dispatchChanged("processes", null); });
    await landed();
    assert.deepEqual(asked, ["0", "6"]);
    assert.equal(shown(), "start\n100%\nend");
  });
});

test("conversation parent ignores historical update fixtures", async () => {
  const calls = [];
  respond = async (...args) => { calls.push(args); throw new Error("unexpected update request"); };
  const previousSessionId = useSessionStore.getState().currentSessionId;
  useSessionStore.setState({ currentSessionId: "session-one" });
  try {
    // The transcript asks the Agents list whether this conversation is always-on.
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    const WithQueries = () => createElement(QueryClientProvider, { client }, createElement(MessageList));
    await mount(WithQueries, {}, async (host) => {
      window.dispatchEvent(new CustomEvent("op:self-update-test-object", {
        detail: { phase: "pending", session_id: "session-one", update_id: "update-one" },
      }));
      window.dispatchEvent(new CustomEvent("op:self-update-reopen", {
        detail: { status: "pending", sessionId: "session-one", updateId: "update-one" },
      }));
      await act(async () => {});
      assert.equal(calls.filter(([url]) => String(url).includes("/api/self-updates")).length, 0);
      assert.equal(host.querySelector('[data-update-id]'), null);
      assert.equal(host.querySelector('[aria-label="Self-update conversation recovery"]'), null);
      assert.doesNotMatch(host.textContent, /Self-update|Update status|Waiting for the original conversation/);
    });
  } finally {
    useSessionStore.setState({ currentSessionId: previousSessionId });
  }
});


test("activity list does not load unselected execution events or debugger bodies", async () => {
  const urls = [];
  respond = async (url) => {
    urls.push(String(url));
    if (String(url).includes("/executions?")) return response({ items: [{ snapshot: {
      execution_id: "exec-one", session_id: "session-one", status: "completed", updated_at: 1,
      event_sequence: 100, status_version: 1,
    } }] });
    if (String(url).includes("/processes")) return response({ items: [] });
    if (String(url).includes("/activity/runs")) return response({ runs: [], offset: 0, total: 0 });
    if (String(url).includes("/activity/roster")) return response({ agents: {}, costs: {}, outgoing: [] });
    throw new Error("Unselected detail should not be requested");
  };
  await mount(RunningPanel, { sessionId: "session-one", active: true }, async () => {
    assert.ok(urls.some(url => url.endsWith("/executions?limit=0")));
    assert.equal(urls.filter(url => /\/(events|debugger)[?]/.test(url)).length, 0);
    // The chart reads the branch's runs once, steps included; no run is opened.
    assert.equal(urls.filter(url => url.includes("/activity/runs")).length, 1);
  });
});
