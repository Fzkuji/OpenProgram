/** "Open with OpenProgram": the chat, project and file one path opens. */
import assert from "node:assert/strict";
import test from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";

const log = (globalThis.__log = []);
const state = (globalThis.__state = { projects: [], created: null });
installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/lib/chat/composer-inbox": "export const queueComposerPrompt = (chat, prompt) => globalThis.__log.push(['prompt', chat, prompt.text, prompt.autoSend]);",
    "@/lib/files/open-local-file": "export const openLocalFile = (path, chat, project) => globalThis.__log.push(['file', path, chat, project?.id ?? null]);",
    "@/lib/format-utils/toast": "export const showToast = (message, options) => globalThis.__log.push(['toast', message, options.tone]);",
    "@/lib/net/fetch-client": "export const jsonFetch = async (url, init) => { const { path } = JSON.parse(init.body); globalThis.__log.push([url, path]); if (globalThis.__state.refused) throw Object.assign(new Error('not a file'), { status: 404 }); return { path: globalThis.__state.resolved ?? path }; };",
    "@/lib/net/ws/socket": "export const getSocket = () => globalThis.__state.socket ?? null;",
    "@/lib/net/ws/ws-request": "export const wsRequest = async (action, payload) => { globalThis.__log.push([action, payload.path, ...(payload.machine_id ? [payload.machine_id] : [])]); return globalThis.__state.created; };",
    "@/lib/projects/list-projects": "export const listSessionProjects = async () => ({ projects: globalThis.__state.projects }); export const forgetProjectLists = () => globalThis.__log.push(['forget_projects']);",
    "@/lib/session-store": "export const useSessionStore = { getState: () => ({ setPendingProject: (chat, project) => globalThis.__log.push(['project', chat, project]) }) };",
    "@/lib/tabs/navigation/open-session": "export const openNewChat = () => 'draft-1';",
    "./bridge-events": "export const showCenterSurface = () => true;",
  },
});
globalThis.WebSocket = { OPEN: 1 };
globalThis.window = new EventTarget();
const { openPathFromSystem, pathInside, projectHolding } = await import("../../lib/desktop/bridge/bridge-open-path.ts");
const { useMachines } = await import("../../lib/machines/store.ts");
useMachines.getState().setSnapshot({ kinds: [], items: [{ id: "ubuntu", name: "Ubuntu", enabled: true,
  connection: { kind: "wsl", label: "WSL", where: "Ubuntu-24.04", known: true, distro: "Ubuntu-24.04" },
  shell: { remote_files: true, instance_scope: "machine" } }] });

test("a path is placed in the project that holds it", () => {
  assert.equal(pathInside("C:\\Work\\app", "c:\\work\\App\\src\\a.ts"), "src/a.ts");
  assert.equal(pathInside("C:\\Work\\app", "C:\\Work\\app2\\a.ts"), null);
  assert.equal(pathInside("/work/app", "/work/App/a.ts"), null, "letter case counts off Windows");
  assert.equal(pathInside("C:\\", "C:\\a.txt"), "a.txt");
  const projects = [
    { id: "home", path: "C:\\", is_default: true },
    { id: "outer", path: "C:\\work" },
    { id: "inner", path: "C:\\work\\app" },
    { id: "remote", path: "C:\\work\\app\\src", machine_id: "gpu" },
  ];
  assert.equal(projectHolding(projects, "C:\\work\\app\\src\\a.ts").id, "inner");
  assert.equal(projectHolding(projects, "D:\\a.ts"), null);
});

test("a folder becomes the project of a new chat once the worker is connected", async () => {
  log.length = 0;
  state.created = { ok: true, project: { id: "p1", path: "C:\\work" } };
  const opening = openPathFromSystem({ kind: "folder", path: "C:\\work" });
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(log, []);
  state.socket = { readyState: 1 };
  window.dispatchEvent(new CustomEvent("op:browser-connection", { detail: { connected: true } }));
  await opening;
  assert.deepEqual(log, [["create_project", "C:\\work"], ["forget_projects"], ["project", "draft-1", "p1"]]);
});

test("a file opens beside a new chat of its project and is named in the message box", async () => {
  log.length = 0;
  state.projects = [{ id: "p2", path: "C:\\work\\app" }];
  await openPathFromSystem({ kind: "file", path: "C:\\work\\app\\src\\a.ts" });
  assert.deepEqual(log, [
    ["project", "draft-1", "p2"], ["prompt", "draft-1", "@src/a.ts ", false],
    ["file", "C:\\work\\app/src/a.ts", "draft-1", "p2"],
  ]);
  log.length = 0;
  await openPathFromSystem({ kind: "file", path: "C:\\docs\\b.md" });
  assert.deepEqual(log, [["/api/files/opened", "C:\\docs\\b.md"], ["prompt", "draft-1", "@C:\\docs\\b.md ", false],
    ["file", "C:\\docs\\b.md", "draft-1", null]], "outside every project nothing is registered but the file");
  log.length = 0;
  await openPathFromSystem({ kind: "file", path: "C:\\work\\app\\my notes.md" });
  assert.deepEqual(log[1], ["prompt", "draft-1", '@"my notes.md" ', false], "a path with a space is quoted");
});

test("a WSL folder opened in the Explorer is the project of its distribution", async () => {
  log.length = 0;
  state.created = { ok: true, project: { id: "p4", path: "/home/me/my app", machine_id: "ubuntu" } };
  await openPathFromSystem({ kind: "folder", path: "\\\\wsl.localhost\\ubuntu-24.04\\home\\me\\my app" });
  assert.deepEqual(log, [["create_project", "/home/me/my app", "ubuntu"], ["forget_projects"], ["project", "draft-1", "p4"]]);
  log.length = 0;
  state.projects = [{ id: "here", path: "/home/me" }, { id: "p4", path: "/home/me/my app", machine_id: "ubuntu" }];
  await openPathFromSystem({ kind: "file", path: "\\\\wsl$\\Ubuntu-24.04\\home\\me\\my app\\图 1.png" });
  assert.deepEqual(log, [["project", "draft-1", "p4"], ["prompt", "draft-1", '@"图 1.png" ', false],
    ["file", "/home/me/my app/图 1.png", "draft-1", "p4"]]);
  log.length = 0;
  await openPathFromSystem({ kind: "file", path: "\\\\wsl$\\Ubuntu-24.04\\etc\\hosts" });
  assert.deepEqual(log[0], ["/api/files/opened", "\\\\wsl$\\Ubuntu-24.04\\etc\\hosts"]);
  // A distribution that is no device, and any other network folder, open as this computer names them.
  for (const path of ["\\\\wsl.localhost\\Debian\\srv", "\\\\server\\share\\a b"]) {
    log.length = 0;
    await openPathFromSystem({ kind: "folder", path });
    assert.deepEqual(log[0], ["create_project", path]);
  }
});

test("a folder the worker refuses is said, with no chat", async () => {
  log.length = 0;
  state.created = { ok: false, error: "not a directory" };
  await openPathFromSystem({ kind: "folder", path: "C:\\gone" });
  assert.deepEqual(log, [["create_project", "C:\\gone"], ["toast", "Couldn't open C:\\gone: not a directory", "error"]]);
});

test("a file that cannot be read is said, with no chat", async () => {
  log.length = 0;
  state.projects = [];
  state.refused = true;
  await openPathFromSystem({ kind: "file", path: "C:\\docs\\gone.md" });
  assert.deepEqual(log, [["/api/files/opened", "C:\\docs\\gone.md"],
    ["toast", "Couldn't open C:\\docs\\gone.md: it is not a file OpenProgram can read", "error"]]);
});
