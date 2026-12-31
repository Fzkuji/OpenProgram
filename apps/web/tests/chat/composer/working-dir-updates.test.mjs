import assert from "node:assert/strict";
import test from "node:test";
import { installLoader } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

installLoader({
  replace: {
    "/lib/net/ws/ws-request.ts": [
      'export const wsRequest = async (action, data) => {',
      '  if (action === "list_projects") return globalThis.projectList(data.session_id);',
      '  if (action === "list_machines") return { items: [] };',
      '  if (action === "set_working_dirs" || action === "create_project") {',
      '    globalThis.folderWrites.push({ action, ...data });',
      '    if (action === "create_project") return { ok: true, project: { id: "proposed" } };',
      '  }',
      '  return null;',
      '};',
      'export const wsListen = () => () => {}, wsFire = () => true;',
    ].join("\n"),
    "/components/chat/top-bar/chips/git-chip.tsx": [
      'import {createElement as h} from "react";',
      'export function GitChip({order, path, onUseFolder}) {',
      '  return path && h("button", {"data-worktree": order, onClick: () => onUseFolder("/new-worktree")}, path);',
      '}',
    ].join("\n"),
    "/components/chat/badges/goal-chip.tsx": "export const GoalChip = () => null;",
    "/components/chat/composer/environment-row/chips/channel-chip.tsx": "export const ChannelChip = () => null;",
    "/components/chat/composer/environment-row/chips/environment-chip.tsx": "export const EnvironmentChip = () => null;",
    "/components/chat/composer/environment-row/chips/worktree-chip.tsx": "export const WorktreeChip = () => null;",
    "/components/chat/composer/environment-row/chips/private-chip.tsx": "export const PrivateChip = () => null;",
    "/components/chat/composer/environment-row/folder-chips.tsx": "export const FolderChips = () => null;",
    "/components/chat/composer/environment-row/chips/web-surface-chip.tsx": "export const WebSurfaceChip = () => null;",
    "/components/chat/top-bar/index.tsx": [
      'export { ProjectBadge } from "@/components/chat/top-bar/menus/project-menu";',
      'export { WorkingDirChips } from "@/components/chat/top-bar/chips/working-dir-chips";',
    ].join("\n"),
  },
});
installDom({ pathname: "/chat" });
globalThis.NodeFilter ??= (await import("linkedom")).NodeFilter;
globalThis.getComputedStyle = window.getComputedStyle = () => new Proxy({}, {
  get: (_, key) => key === "getPropertyValue" ? () => "" : "",
});
globalThis.folderWrites = [];
globalThis.projectList = (session_id) => ({
  // The Worker names a current project only for a conversation; a draft has the one picked for it.
  session_id, current_project_id: session_id ? "p" : null,
  projects: [
    { id: "p", name: "P", path: "/project", is_default: false, source_folders: ["/project/shared"] },
    { id: "proposed", name: "Proposed", path: "/new-worktree", is_default: false },
  ],
});
const { Profiler, createElement: h } = await import("react");
const { SessionScopeProvider } = await import("../../../lib/session-store/session-scope.tsx");
const { useSessionStore } = await import("../../../lib/session-store/index.ts");
const { forgetProjectLists } = await import("../../../lib/projects/list-projects.ts");
const { WorkingDirChips } = await import("../../../components/chat/top-bar/chips/working-dir-chips.tsx");

const { EnvironmentRow } = await import("../../../components/chat/composer/environment-row/environment-row.tsx");

test("working folder chips apply an explicit empty override and only update when the ordered paths change", async () => {
  let commits = 0;
  const show = (sid) => h(SessionScopeProvider, { sid },
    h(Profiler, { id: "folders", onRender: () => { commits++; } }, h(WorkingDirChips)));
  const view = await render(show("one"));
  const paths = () => Array.from(view.container.querySelectorAll(".workdir-badge[data-path]"), node => node.dataset.path);
  const update = (sid, paths) => view.act(() => useSessionStore.getState().setAdditionalWorkingDirs(sid, paths));
  try {
    assert.deepEqual(paths(), ["/project/shared"]);
    await update("one", []);
    assert.deepEqual(paths(), []);
    const empty = commits;
    await update("one", []);
    assert.equal(commits, empty, "an unchanged load does not redisplay the picker");
    await update("one", ["/a", "/b"]);
    const filled = commits;
    await update("one", ["/a", "/b"]);
    await update("two", ["/other"]);
    assert.equal(commits, filled);
    await update("one", ["/b", "/a"]);
    assert.deepEqual(paths(), ["/b", "/a"]);
    await view.rerender(show("two"));
    assert.deepEqual(paths(), ["/other"]);
    await view.rerender(show("one"));
    assert.deepEqual(paths(), ["/b", "/a"]);
  } finally { await view.unmount(); }
});

function pane(sid) {
  return h("section", { "data-pane": sid },
    h(SessionScopeProvider, { sid }, h(EnvironmentRow, { sessionId: sid.startsWith("local_") ? null : sid })));
}

function resetFolders(initial, pendingProjectsByChat = {}) {
  useSessionStore.setState({ additionalWorkingDirsBySession: initial, pendingProjectsByChat });
  globalThis.folderWrites = [];
}

test("the project worktree action updates its own pane once, including when another pane shows the same chat", async () => {
  resetFolders({ split: ["/selected"], other: ["/other"] });
  const view = await render(h("div", null, pane("split"), pane("other"), pane("split")));
  try {
    const action = view.container.querySelector('[data-pane="split"] [data-worktree="0"]');
    await view.act(() => action.click());
    const dirs = ["/selected", "/new-worktree"];
    assert.deepEqual(globalThis.folderWrites, [{ action: "set_working_dirs", session_id: "split", dirs }]);
    assert.deepEqual(useSessionStore.getState().additionalWorkingDirsBySession, { split: dirs, other: ["/other"] });
    assert.equal(view.container.querySelectorAll('[data-pane="split"] [data-path="/new-worktree"]').length, 2);
    await view.act(() => action.click());
    assert.equal(globalThis.folderWrites.length, 1, "no duplicate grant");
  } finally { await view.unmount(); }
});

test("a draft main worktree changes only that draft’s pending project", async () => {
  resetFolders({ saved: ["/saved"] }, { local_draft: "p" });
  const view = await render(h("div", null, pane("local_draft"), pane("saved")));
  try {
    const action = view.container.querySelector('[data-pane="local_draft"] [data-worktree="0"]');
    await view.act(() => action.click());
    assert.deepEqual(globalThis.folderWrites, [{ action: "create_project", path: "/new-worktree", session_id: "" }]);
    assert.deepEqual(useSessionStore.getState().pendingProjectsByChat, { local_draft: "proposed" });
    assert.deepEqual(useSessionStore.getState().additionalWorkingDirsBySession, { saved: ["/saved"] });
  } finally { await view.unmount(); }
});

async function beginChoice(view, expectLocal = true) {
  const pending = Promise.withResolvers();
  const calls = [];
  globalThis.fetch = async (url, request) => {
    calls.push([url, request.method]);
    return pending.promise;
  };
  await view.act(() => view.container.querySelector('[aria-label="Add working folder"]').click());
  const entry = Array.from(document.querySelectorAll("span")).find(e => e.textContent === "Choose folder…");
  await view.act(() => entry.click());
  if (!expectLocal && calls.length) {
    await view.act(() => pending.resolve(Response.json({ path: "/mac-local" })));
    assert.deepEqual(globalThis.folderWrites, [], "a remote or unknown project cannot gain a local folder");
  }
  assert.deepEqual(calls, expectLocal ? [["/api/pick-folder", "POST"]] : []);
  return pending;
}

test("a native folder chooser cannot transfer an earlier pane’s access to the newly bound chat", async () => {
  const initial = { source: ["/source"], target: ["/target"] };
  resetFolders(initial);
  const view = await render(pane("source"));
  try {
    const pending = await beginChoice(view);
    await view.rerender(pane("target"));
    await view.act(() => pending.resolve(Response.json({ path: "/private" })));
    assert.deepEqual(globalThis.folderWrites, []);
    assert.deepEqual(useSessionStore.getState().additionalWorkingDirsBySession, initial);
  } finally { await view.unmount(); }
});

test("an active folder chooser uses the latest list in its own pane", async () => {
  resetFolders({ active: ["/before"] });
  const view = await render(pane("active"));
  try {
    const pending = await beginChoice(view);
    await view.act(() => useSessionStore.getState().setAdditionalWorkingDirs("active", ["/after"]));
    await view.act(() => pending.resolve(Response.json({ path: "/chosen" })));
    const dirs = ["/after", "/chosen"];
    assert.deepEqual(globalThis.folderWrites, [{ action: "set_working_dirs", session_id: "active", dirs }]);
    assert.deepEqual(useSessionStore.getState().additionalWorkingDirsBySession.active, dirs);
  } finally { await view.unmount(); }
});

test("closing and returning to a pane invalidates pending choices and their errors", async () => {
  resetFolders({ rebind: ["/kept"] });
  const view = await render(pane("rebind"));
  try {
    const pending = await beginChoice(view);
    await view.rerender(pane("elsewhere"));
    await view.rerender(pane("rebind"));
    await view.act(() => pending.reject(new Error("expired chooser")));
    assert.ok(!document.querySelector('[role="alert"]'));
    const retry = await beginChoice(view);
    await view.act(() => retry.reject(new Error("current chooser")));
    assert.match(document.querySelector('[role="alert"]').textContent, /current chooser/);
    assert.deepEqual(globalThis.folderWrites, []);
  } finally { await view.unmount(); }
});

test("while a new pane is loading or failed, its folders do not inherit the last chat’s project", async () => {
  resetFolders({});
  const previous = globalThis.projectList;
  const pending = Promise.withResolvers();
  globalThis.projectList = sid => sid === "failed" ? pending.promise : previous(sid);
  const view = await render(pane("existing"));
  const project = () => view.container.querySelector(".project-badge .badge-short").textContent;
  try {
    assert.equal(project(), "P");
    await view.rerender(pane("failed"));
    assert.equal(project(), "Project");
    assert.ok(!view.container.querySelector("[data-worktree]"));
    await view.act(() => pending.resolve(null));
    assert.equal(project(), "Project");
    assert.ok(!view.container.querySelector("[data-path]"));
    globalThis.projectList = previous;
    await view.act(() => window.dispatchEvent(new Event("project-changed")));
    assert.equal(project(), "P");
    assert.ok(view.container.querySelector('[data-path="/project/shared"]'));
  } finally { globalThis.projectList = previous; await view.unmount(); }
});

test("a late project listing cannot activate the previous chat’s Git menu in a different pane", async () => {
  resetFolders({});
  const previous = globalThis.projectList;
  const pending = Promise.withResolvers();
  globalThis.projectList = sid => sid === "late" ? pending.promise : previous(sid);
  const view = await render(pane("late"));
  try {
    await view.rerender(pane("newer"));
    await view.act(() => pending.resolve({
      session_id: "late", current_project_id: "q",
      projects: [{ id: "q", name: "Q", path: "/other", source_folders: ["/other/private"] }],
    }));
    assert.equal(view.container.querySelector('[data-worktree="0"]').textContent, "/project");
    assert.equal(view.container.querySelector(".project-badge .badge-short").textContent, "P");
    assert.ok(!view.container.querySelector('[data-path="/other/private"]'));
  } finally { globalThis.projectList = previous; await view.unmount(); }
});

test("a successful refresh updates both the readable machine and the project folders", async () => {
  resetFolders({});
  const previous = globalThis.projectList;
  const view = await render(pane("machine"));
  try {
    const pending = await beginChoice(view);
    globalThis.projectList = sid => ({
      session_id: sid, current_project_id: "p",
      projects: [{ id: "p", name: "SSH", path: "/remote", machine_id: "ssh", source_folders: ["/ssh-extra"] }],
    });
    await view.act(() => window.dispatchEvent(new Event("project-changed")));
    assert.equal(view.container.querySelector(".project-badge .badge-short").textContent, "SSH");
    assert.ok(view.container.querySelector('[data-path="/ssh-extra"]'));
    assert.ok(!view.container.querySelector("[data-worktree]"), "no local Git over a remote path");
    await view.act(() => pending.resolve(Response.json({ path: "/local-only" })));
    assert.deepEqual(globalThis.folderWrites, []);
    globalThis.projectList = () => null;
    await view.act(() => window.dispatchEvent(new Event("project-changed")));
    await view.act(() => useSessionStore.getState().setAdditionalWorkingDirs("machine", ["/ssh-next"]));
    assert.equal(view.container.querySelector(".project-badge .badge-short").textContent, "SSH");
    assert.ok(!view.container.querySelector("[data-worktree]"), "failed refresh cannot restore local actions");
    globalThis.projectList = sid => ({ session_id: sid, projects: null });
    await view.act(() => window.dispatchEvent(new Event("project-changed")));
    await view.act(() => useSessionStore.getState().setAdditionalWorkingDirs("machine", ["/ssh-latest"]));
    assert.ok(!view.container.querySelector("[data-worktree]"), "an unreadable registry cannot restore local actions");
  } finally { globalThis.projectList = previous; await view.unmount(); }
});

test("project folder updates during a native choice are kept when there is no explicit override", async () => {
  resetFolders({});
  const previous = globalThis.projectList;
  const view = await render(pane("inherited"));
  try {
    const pending = await beginChoice(view);
    globalThis.projectList = sid => ({
      session_id: sid, current_project_id: "p",
      projects: [{ id: "p", name: "P", path: "/project", source_folders: ["/refreshed"] }],
    });
    await view.act(() => window.dispatchEvent(new Event("project-changed")));
    assert.ok(view.container.querySelector('[data-path="/refreshed"]'));
    await view.act(() => pending.resolve(Response.json({ path: "/chosen" })));
    const dirs = ["/refreshed", "/chosen"];
    assert.deepEqual(globalThis.folderWrites, [{ action: "set_working_dirs", session_id: "inherited", dirs }]);
  } finally { globalThis.projectList = previous; await view.unmount(); }
});

test("an unacknowledged local draft adds folders to its own first message only", async () => {
  forgetProjectLists(); // the test before answered with projects of its own
  resetFolders({ savedChat: ["/stable"] }, { local_unacknowledged: "p" });
  const view = await render(pane("local_unacknowledged"));
  try {
    const pending = await beginChoice(view);
    await view.act(() => pending.resolve(Response.json({ path: "/draft-only" })));
    assert.deepEqual(globalThis.folderWrites, []);
    assert.deepEqual(useSessionStore.getState().additionalWorkingDirsBySession, {
      local_unacknowledged: ["/project/shared", "/draft-only"], savedChat: ["/stable"],
    });
  } finally { await view.unmount(); }
});

test("returning to a cached SSH project keeps its inherited folders and machine after a failed reload", async () => {
  resetFolders({});
  const previous = globalThis.projectList;
  globalThis.projectList = sid => ({
    session_id: sid, current_project_id: "q",
    projects: [{ id: "q", name: "Remote", path: "/remote", machine_id: "ssh", source_folders: ["/ssh-extra"] }],
  });
  const view = await render(pane("remote"));
  try {
    await view.rerender(pane("early"));
    await view.rerender(pane("remote"));
    const label = () => view.container.querySelector(".project-badge .badge-short").textContent;
    assert.equal(label(), "Remote");
    globalThis.projectList = () => null;
    await view.act(() => window.dispatchEvent(new Event("project-changed")));
    await beginChoice(view, false);
    assert.equal(label(), "Remote");
    assert.ok(view.container.querySelector('[data-path="/ssh-extra"]'));
    assert.ok(!view.container.querySelector("[data-worktree]"));
    assert.deepEqual(globalThis.folderWrites, []);
  } finally { globalThis.projectList = previous; await view.unmount(); }
});

test("without an initial project answer a pane cannot send a local path to an unknown machine", async () => {
  resetFolders({ unknown: ["/existing"] });
  const previous = globalThis.projectList;
  globalThis.projectList = () => null;
  const view = await render(pane("unknown"));
  try {
    await beginChoice(view, false);
    assert.deepEqual(globalThis.folderWrites, []);
    assert.deepEqual(useSessionStore.getState().additionalWorkingDirsBySession, { unknown: ["/existing"] });
    assert.ok(!view.container.querySelector("[data-worktree]"));
  } finally { globalThis.projectList = previous; await view.unmount(); }
});

test("an explicit unresolved binding cannot inherit a different default project's local machine", async () => {
  resetFolders({ missing: ["/saved"] });
  const previous = globalThis.projectList;
  globalThis.projectList = sid => ({
    session_id: sid, current_project_id: "lost",
    projects: [{ id: "default", name: "Home", is_default: true, path: "/home" }],
  });
  const view = await render(pane("missing"));
  try {
    await beginChoice(view, false);
    assert.ok(!view.container.querySelector("[data-worktree]"));
    assert.equal(view.container.querySelector(".project-badge .badge-short").textContent, "Project");
    assert.deepEqual(globalThis.folderWrites, []);
  } finally { globalThis.projectList = previous; await view.unmount(); }
});

test("returning to a cached local chat still adds to its inherited folders when a reread fails", async () => {
  resetFolders({});
  const previous = globalThis.projectList;
  const view = await render(pane("cached-local"));
  try {
    await view.rerender(pane("second-local"));
    await view.rerender(pane("cached-local"));
    globalThis.projectList = () => null;
    await view.act(() => window.dispatchEvent(new Event("project-changed")));
    const pending = await beginChoice(view);
    await view.act(() => pending.resolve(Response.json({ path: "/chosen" })));
    const dirs = ["/project/shared", "/chosen"];
    assert.deepEqual(globalThis.folderWrites, [{ action: "set_working_dirs", session_id: "cached-local", dirs }]);
  } finally { globalThis.projectList = previous; await view.unmount(); }
});

test("a cached machine change in a second pane cannot revive the old local project on a later offline visit", async () => {
  resetFolders({});
  const previous = globalThis.projectList;
  const view = await render(pane("revisit"));
  const label = () => view.container.querySelector(".project-badge .badge-short").textContent;
  try {
    assert.equal(label(), "P");
    globalThis.projectList = sid => sid === "revisit" ? {
      session_id: sid, current_project_id: "p",
      projects: [{ id: "p", name: "SSH", path: "/remote", machine_id: "ssh", source_folders: ["/ssh"] }],
    } : null;
    await view.rerender(pane("offline"));
    await view.act(() => window.dispatchEvent(new Event("project-changed")));
    const other = await render(pane("revisit"));
    try {
      await view.rerender(pane("revisit"));
      assert.equal(label(), "SSH");
    } finally { await other.unmount(); }
    globalThis.projectList = () => null;
    await view.act(() => window.dispatchEvent(new Event("project-changed")));
    assert.equal(label(), "SSH");
    assert.ok(view.container.querySelector('[data-path="/ssh"]'));
    await view.rerender(pane("offline"));
    await view.rerender(pane("revisit"));
    await beginChoice(view, false);
    assert.equal(label(), "Project");
    assert.ok(!view.container.querySelector('[data-path="/project/shared"]'));
    assert.ok(!view.container.querySelector("[data-worktree]"));
    assert.deepEqual(globalThis.folderWrites, []);
  } finally { globalThis.projectList = previous; await view.unmount(); }
});

test("a successful read in a second pane invalidates an open local chooser in the first pane", async () => {
  resetFolders({});
  const previous = globalThis.projectList;
  const view = await render(pane("pending-peer"));
  try {
    const chooser = await beginChoice(view);
    globalThis.projectList = () => null;
    await view.act(() => window.dispatchEvent(new Event("project-changed")));
    globalThis.projectList = sid => ({
      session_id: sid, current_project_id: "p",
      projects: [{ id: "p", name: "SSH", path: "/remote", machine_id: "ssh", source_folders: ["/ssh"] }],
    });
    const other = await render(pane("pending-peer"));
    try {
      assert.equal(other.container.querySelector(".project-badge .badge-short").textContent, "SSH");
      assert.equal(view.container.querySelector(".project-badge .badge-short").textContent, "SSH");
      assert.ok(view.container.querySelector('[data-path="/ssh"]'));
      await view.act(() => chooser.resolve(Response.json({ path: "/mac-local" })));
      assert.deepEqual(globalThis.folderWrites, []);
    } finally { await other.unmount(); }
  } finally { globalThis.projectList = previous; await view.unmount(); }
});

test("creating a brand-new project in a draft keeps the pending project even when the cached list predates creation", async () => {
  forgetProjectLists();
  resetFolders({});
  const previous = globalThis.projectList;
  const { ProjectMenu } = await import("../../../components/chat/top-bar/menus/project-menu.tsx");
  const { useMachines } = await import("../../../lib/machines/store.ts");
  const LOCAL = {
    id: "local", name: "This computer", enabled: true, status: { state: "connected" },
    connection: { kind: "local", label: "", where: "", known: true },
    shell: { remote_files: false, instance_scope: "machine" },
  };
  useMachines.setState({ items: [LOCAL], kinds: [], loaded: true });
  let serverProjects = [
    { id: "default", name: "Home", path: "/Users/me", is_default: true },
  ];
  globalThis.projectList = (sid) => ({
    session_id: sid, current_project_id: null, projects: [...serverProjects],
  });
  const view = await render(h(SessionScopeProvider, { sid: "local_pcloud_draft" },
    h(EnvironmentRow, { sessionId: null }),
    h(ProjectMenu, {
      onClose() {},
      pickFolder: async () => null,
      openOn: async (machine) => {
        // Simulate server persisting the newly created project on create_project.
        serverProjects = [
          ...serverProjects,
          { id: "proposed", name: "Research Assistant Professor", path: "/Users/me/pCloud Drive/Archive/3. PhD/Research Assistant Professor", is_default: false },
        ];
        return { path: "/Users/me/pCloud Drive/Archive/3. PhD/Research Assistant Professor", machineId: machine.id };
      },
    }),
  ));
  try {
    assert.equal(view.container.querySelector(".project-badge .badge-short").textContent, "Home");
    await view.act(() => view.container.querySelector("button[data-open-folder]").click());
    assert.deepEqual(useSessionStore.getState().pendingProjectsByChat, { local_pcloud_draft: "proposed" });
    assert.equal(view.container.querySelector(".project-badge .badge-short").textContent, "Research Assistant Professor");
  } finally {
    globalThis.projectList = previous;
    forgetProjectLists();
    await view.unmount();
  }
});

test("a draft worktree creating a brand-new project not yet in cache keeps the pending project", async () => {
  forgetProjectLists();
  resetFolders({}, { local_wt_draft: "p" });
  const previous = globalThis.projectList;
  let serverProjects = [
    { id: "p", name: "P", path: "/project", is_default: false, source_folders: [] },
  ];
  let created = false;
  globalThis.projectList = (sid) => ({
    session_id: sid,
    current_project_id: null,
    projects: created
      ? [...serverProjects, { id: "proposed", name: "Proposed", path: "/new-worktree", is_default: false }]
      : [...serverProjects],
  });
  const view = await render(pane("local_wt_draft"));
  try {
    assert.equal(view.container.querySelector(".project-badge .badge-short").textContent, "P");
    created = true;
    await view.act(() => view.container.querySelector('[data-worktree="0"]').click());
    assert.deepEqual(useSessionStore.getState().pendingProjectsByChat, { local_wt_draft: "proposed" });
    assert.equal(view.container.querySelector(".project-badge .badge-short").textContent, "Proposed");
  } finally {
    globalThis.projectList = previous;
    forgetProjectLists();
    await view.unmount();
  }
});

test("WorkingDirChips reconciles a genuinely missing draft project against a fresh server list, but keeps it when the re-read fails", async () => {
  forgetProjectLists();
  const previous = globalThis.projectList;
  let listCalls = 0;
  let serverProjects = [
    { id: "default", name: "Home", path: "/Users/me", is_default: true },
  ];
  globalThis.projectList = (sid) => {
    listCalls += 1;
    return { session_id: sid, current_project_id: null, projects: [...serverProjects] };
  };
  resetFolders({}, { local_reconcile: "default" });
  const view = await render(pane("local_reconcile"));
  try {
    assert.equal(listCalls, 1);
    // Case 1: pending project was created elsewhere before projects_changed invalidated cache.
    serverProjects = [...serverProjects, { id: "fresh-remote", name: "Fresh", path: "/work/fresh", is_default: false }];
    await view.act(() => useSessionStore.getState().setPendingProject("local_reconcile", "fresh-remote"));
    assert.equal(useSessionStore.getState().pendingProjectsByChat.local_reconcile, "fresh-remote");
    assert.equal(view.container.querySelector(".project-badge .badge-short").textContent, "Fresh");

    // Case 2: pending project is missing from cache AND confirmation re-read fails -> keep choice.
    globalThis.projectList = () => null;
    await view.act(() => useSessionStore.getState().setPendingProject("local_reconcile", "deleted-offline"));
    assert.equal(useSessionStore.getState().pendingProjectsByChat.local_reconcile, "deleted-offline");

    // Case 3: server answers with a fresh list that genuinely omits the pending project -> clear choice.
    globalThis.projectList = (sid) => ({ session_id: sid, current_project_id: null, projects: [...serverProjects] });
    await view.act(() => window.dispatchEvent(new Event("project-changed")));
    assert.equal(useSessionStore.getState().pendingProjectsByChat.local_reconcile, undefined);
  } finally {
    globalThis.projectList = previous;
    forgetProjectLists();
    await view.unmount();
  }
});
