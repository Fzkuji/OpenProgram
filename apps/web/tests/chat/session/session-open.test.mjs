import assert from "node:assert/strict";
import { test } from "node:test";
import { installLoader } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

installLoader({ transpileTs: true });
installDom({ pathname: "/chat" });
globalThis.fetch = async () => ({ status: 200, ok: true, json: async () => ({}) });
class Transport extends window.EventTarget {
  static OPEN = 1;
  readyState = Transport.OPEN;
  sent = [];
  send(raw) { this.sent.push(JSON.parse(raw)); }
  answer(type, data) {
    this.dispatchEvent(Object.assign(new Event("message"), { data: JSON.stringify({ type, data }) }));
  }
}
globalThis.WebSocket = Transport;
const { createElement: h, Profiler } = await import("react");
const { setSocket } = await import("../../../lib/net/ws/socket.ts");
const { requestSessionLoad, acceptSessionLoad, disposeSessionLoads } = await import("../../../lib/runtime-bridge/session/session-load.ts");
const { loadSessionData } = await import("../../../lib/runtime-bridge/session/conversations.ts");
const { useSessionStore } = await import("../../../lib/session-store/index.ts");
const { SessionScopeProvider, dropSessionStore } = await import("../../../lib/session-store/session-scope.tsx");
const { usePermissionMode } = await import("../../../components/chat/composer/controls/toggles/use-permission-mode.ts");
const { useSandboxToggle } = await import("../../../components/chat/composer/controls/toggles/use-sandbox-toggle.ts");
const { useCurrentProject } = await import("../../../lib/files/files-shared.ts");
const { listSessionProjects, forgetProjectLists } = await import("../../../lib/projects/list-projects.ts");

function connect(t) {
  const socket = new Transport();
  setSocket(socket);
  t.after(() => {
    disposeSessionLoads(socket);
    socket.dispatchEvent(new Event("close"));
    setSocket(null);
    forgetProjectLists();
  });
  return socket;
}

function Controls({ sid }) {
  const permission = usePermissionMode();
  const sandbox = useSandboxToggle(sid, true);
  return h("span", null, JSON.stringify([permission.mode, sandbox.sandbox]));
}

for (const snapshot of ["complete", "missing", "complete-branch", "missing-branch"]) {
  test("opening a conversation reads only settings absent from its " + snapshot + " response", async t => {
    const sid = "load-" + snapshot;
    const socket = connect(t);
    const reads = () => socket.sent.filter(frame => ["set_permission", "set_sandbox"].includes(frame.action));
    assert.ok(requestSessionLoad({ action: "load_session", session_id: sid }));
    const request = socket.sent[0];
    const view = await render(h(SessionScopeProvider, { sid }, h(Controls, { sid })));
    try {
      assert.deepEqual(reads(), []);
      const branch = snapshot.endsWith("-branch") ? "current" : null;
      const settings = snapshot.startsWith("complete")
        ? { permission_mode: "ask", permission_version: branch ? 0 : 3, sandbox: true, sandbox_available: true } : {};
      await view.act(async () => {
        assert.ok(acceptSessionLoad(socket, {
          id: sid, request_id: request.request_id, settings, active_branch_id: branch, turns: [], branches: { session_id: sid, branches: [] },
        }, loadSessionData));
      });
      assert.equal(useSessionStore.getState().transcriptReadStatus[sid], "ready");
      if (snapshot.startsWith("complete")) {
        assert.deepEqual(reads(), []);
        assert.equal(view.container.textContent, '["ask",true]');
      } else {
        assert.deepEqual(reads().map(f => f.action).sort(), ["set_permission", "set_sandbox"]);
        assert.ok(reads().every(f => f.session_id === sid && (branch ? f.branch_id === branch : f.expected_branch_id === null)));
      }
    } finally {
      await view.unmount();
      dropSessionStore(sid);
    }
  });
}

test("failed and superseded session reads never expose an intermediate ready state", t => {
  const socket = connect(t);
  const sid = "replacement";
  const seen = [];
  const off = useSessionStore.subscribe(s => {
    const current = s.transcriptReadStatus[sid];
    if (current !== seen.at(-1)) seen.push(current);
  });
  t.after(off);
  const send = () => requestSessionLoad({ action: "load_session", session_id: sid }, true);
  const apply = callback => acceptSessionLoad(socket, {
    id: sid, request_id: socket.sent.at(-1).request_id,
  }, callback);
  send();
  send();
  apply(() => {});
  assert.equal(socket.sent.length, 2);
  assert.throws(() => apply(() => { throw new Error("incomplete data"); }), /incomplete data/);
  assert.deepEqual(seen, ["loading", "error"]);
  send();
  apply(() => send());
  assert.equal(seen.at(-1), "loading");
  apply(() => {});
  assert.deepEqual(seen, ["loading", "error", "loading", "ready"]);
});

function Project({ sid }) {
  const project = useCurrentProject({ sessionId: sid, chatKey: sid });
  return h("span", null, project === undefined ? "unknown" : project?.path ?? "empty");
}

function projectReply(socket, path) {
  const request = socket.sent.at(-1);
  assert.equal(request.action, "list_projects");
  socket.answer("projects_list", {
    ...request, projects: path ? [{ id: "bound", path }] : [], current_project_id: "bound",
  });
}

test("returning to a cached project paints the right folder once, including a new file link", async t => {
  const socket = connect(t);
  for (const sid of ["left", "right"]) {
    const pending = listSessionProjects(sid);
    projectReply(socket, "/" + sid);
    await pending;
  }
  let commits = 0;
  const pane = sid => h(Profiler, { id: sid, onRender: () => { commits++; } }, h(Project, { sid }));
  const view = await render(pane("left"));
  try {
    assert.equal(view.container.textContent, "/left");
    assert.equal(commits, 1);
    await view.rerender(pane("right"));
    assert.equal(view.container.textContent, "/right");
    assert.equal(commits, 2);
    await view.rerender(pane("left"));
    assert.equal(view.container.textContent, "/left");
    assert.equal(commits, 3);
    assert.equal(socket.sent.length, 2);
  } finally { await view.unmount(); }
});

test("file readers wait for fresh data after a failed refresh and recover on another reader's retry", async t => {
  const socket = connect(t);
  const view = await render(h(Project, { sid: "active" }));
  const change = () => view.act(async () => { window.dispatchEvent(new Event("project-changed")); });
  try {
    assert.equal(view.container.textContent, "unknown");
    await view.act(async () => projectReply(socket, "/confirmed"));
    assert.equal(view.container.textContent, "/confirmed");
    await change();
    assert.equal(view.container.textContent, "unknown");
    await view.act(async () => {
      socket.answer("projects_list", { ...socket.sent.at(-1), status: "error" });
    });
    assert.equal(view.container.textContent, "unknown");
    await view.act(async () => {
      const retry = listSessionProjects("active");
      projectReply(socket, "/confirmed");
      await retry;
    });
    assert.equal(view.container.textContent, "/confirmed");
    await change();
    const older = socket.sent.at(-1);
    await change();
    await view.act(async () => projectReply(socket, "/current"));
    await view.act(async () => {
      socket.answer("projects_list", { ...older, projects: [], current_project_id: null });
    });
    assert.equal(view.container.textContent, "/current");
    await change();
    await view.act(async () => projectReply(socket, null));
    assert.equal(view.container.textContent, "empty");
  } finally { await view.unmount(); }
});

test("a draft project choice retries an unanswered listing and stays scoped to that draft", async t => {
  const socket = connect(t);
  function Draft({ name }) {
    const project = useCurrentProject({ sessionId: null, chatKey: name });
    return h("span", null, project?.path ?? "unknown");
  }
  const view = await render(h(Draft, { name: "left" }));
  try {
    await view.act(async () => socket.answer("projects_list", { ...socket.sent.at(-1), status: "error" }));
    await view.act(async () => useSessionStore.getState().setPendingProject("left", "chosen"));
    assert.equal(socket.sent.length, 2);
    await view.act(async () => socket.answer("projects_list", {
      ...socket.sent.at(-1), projects: [{ id: "chosen", path: "/chosen" }, { id: "default", path: "/other" }],
      current_project_id: "default",
    }));
    assert.equal(view.container.textContent, "/chosen");
    await view.rerender(h(Draft, { name: "right" }));
    assert.equal(view.container.textContent, "/other");
    await view.rerender(h(Draft, { name: "left" }));
    assert.equal(view.container.textContent, "/chosen");
    assert.equal(socket.sent.length, 2);
  } finally { await view.unmount(); }
});

test("a file reader cannot extend a closed folder chooser's stale selection", async t => {
  const socket = connect(t);
  const { peekSessionProjects, subscribeSessionProjects } = await import("../../../lib/projects/list-projects.ts");
  const view = await render(h(Project, { sid: "closed-chooser" }));
  const close = subscribeSessionProjects("closed-chooser", () => {});
  try {
    await view.act(async () => projectReply(socket, "/old-local"));
    await view.act(async () => { window.dispatchEvent(new Event("project-changed")); });
    assert.equal(view.container.textContent, "unknown");
    assert.equal(peekSessionProjects("closed-chooser")?.projects[0].path, "/old-local");
    close();
    assert.equal(peekSessionProjects("closed-chooser"), null);
    await view.act(async () => projectReply(socket, "/new-remote"));
    assert.equal(view.container.textContent, "/new-remote");
  } finally { close(); await view.unmount(); }
});

test("refreshing the History registry also refreshes mounted file readers once per conversation", async t => {
  const { readHistoryProjects } = await import("../../../lib/projects/history-projects.ts");
  const socket = connect(t);
  const inactive = listSessionProjects("inactive");
  projectReply(socket, "/idle");
  await inactive;
  const view = await render(h("div", null, h(Project, { sid: "active" }), h(Project, { sid: "active" })));
  const keys = () => socket.sent.map(f => f.session_id);
  try {
    await view.act(async () => projectReply(socket, "/working"));
    assert.equal(view.container.textContent, "/working/working");
    await view.act(async () => {
      forgetProjectLists();
      const history = readHistoryProjects();
      await Promise.resolve(); // the registry takes the projects the mounted readers ask for
      projectReply(socket, "/registry");
      assert.equal((await history)[0].path, "/registry");
    });
    assert.deepEqual(keys(), ["inactive", "active", "active"]);
    assert.equal(view.container.textContent, "/registry/registry");
    const stale = socket.sent.at(-1);
    await view.act(async () => {
      window.dispatchEvent(new Event("project-changed"));
      forgetProjectLists();
    });
    assert.deepEqual(keys(), ["inactive", "active", "active", "active"]);
    await view.act(async () => projectReply(socket, "/relocated"));
    await view.act(async () => socket.answer("projects_list", { ...stale, projects: [] }));
    assert.equal(view.container.textContent, "/relocated/relocated");
  } finally { await view.unmount(); }
  forgetProjectLists();
  await Promise.resolve();
  assert.equal(keys().length, 4);
});

test("a disconnected file reader waits for the new connection and shares its first project read", async t => {
  const socket = connect(t);
  const view = await render(h(Project, { sid: "online" }));
  const connected = value => window.dispatchEvent(new CustomEvent("op:browser-connection", { detail: { connected: value } }));
  try {
    await view.act(async () => projectReply(socket, "/before"));
    await view.act(async () => { connected(false); forgetProjectLists(); });
    assert.equal(view.container.textContent, "unknown");
    assert.equal(socket.sent.length, 1);
    await view.act(async () => {
      connected(true);
      const direct = listSessionProjects("online");
      projectReply(socket, "/after");
      await direct;
    });
    assert.equal(view.container.textContent, "/after");
    assert.equal(socket.sent.length, 2);
  } finally { await view.unmount(); }
});
