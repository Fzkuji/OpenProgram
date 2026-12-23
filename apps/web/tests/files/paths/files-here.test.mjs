/** Which projects and files a program on this computer can open. */
import assert from "node:assert/strict";
import test from "node:test";
import { installLoader } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

globalThis.__opened = [];
installLoader({
  stubs: {
    "@/lib/net/ws/ws-request": "export const wsRequest = async (action, payload) => action === 'list_projects' ? { session_id: payload.session_id, projects: globalThis.__projects } : null;",
    "@/lib/tabs/center-tabs-store": "export const useCenterTabs = { getState: () => ({ openFilePreview: (chat, target) => { globalThis.__opened.push(['source', target.path]); return true; } }) };",
    "./open-html-page": "export const openHtmlPage = (path) => { globalThis.__opened.push(['page', path]); return true; };",
  },
});
installDom();
window.location.hostname = "127.0.0.1";
window.openprogramDesktop = {};
const { createElement } = await import("react");
const { projectFilesReadable, projectFolderHere, useMachines } = await import("../../../lib/machines/store.ts");
const { useProjectFolderHere } = await import("../../../lib/files/files-here.ts");
const { openLocalFile } = await import("../../../lib/files/open-local-file.ts");
const { listSessionProjects } = await import("../../../lib/projects/list-projects.ts");

const remote = { remote_files: true, instance_scope: "machine" };
const machine = (id, kind, shell) => ({ id, name: id, enabled: true, connection: { kind, label: kind, where: id, known: true }, ...(shell ? { shell } : {}) });
const items = [
  machine("ubuntu", "wsl", remote), machine("devbox", "ssh", remote), machine("studio", "openprogram"),
  machine("box", "docker", { remote_files: false, instance_scope: "conversation" }),
];
globalThis.__projects = [
  { id: "p-here", path: "/work/a" }, { id: "p-box", path: "/work/b", machine_id: "box" }, { id: "p-gone", path: "/x", machine_id: "gone" },
  { id: "p-wsl", path: "/home/me/a", machine_id: "ubuntu" }, { id: "p-ssh", path: "/home/me/a", machine_id: "devbox" },
  { id: "@studio/p", path: "/work/a", machine_id: "studio" },
];

test("a folder is here on this computer and in Docker only; its files are read wherever a machine answers", () => {
  const of = (check) => globalThis.__projects.filter((project) => check(project, items)).map(({ id }) => id);
  assert.deepEqual(of(projectFolderHere), ["p-here", "p-box"]);
  assert.deepEqual(of(projectFilesReadable), ["p-here", "p-box", "p-wsl", "p-ssh", "@studio/p"]);
});

test("a component that knows a project's id only asks the project list", async () => {
  useMachines.getState().setSnapshot({ kinds: [], items });
  await listSessionProjects(null);
  const Here = ({ id }) => String(useProjectFolderHere(id));
  for (const [id, here] of [["p-here", "true"], ["p-wsl", "false"], ["@studio/p", "false"], ["", "true"]]) {
    const view = await render(createElement(Here, { id }));
    assert.equal(view.container.textContent, here, id);
    await view.unmount();
  }
});

test("a web page of a project on another machine shows its source", () => {
  const [here, , , wsl] = globalThis.__projects;
  openLocalFile("/work/a/i.html", "s1", here);
  openLocalFile("/home/me/a/i.html", "s1", wsl);
  // A file the chat keeps here, whatever machine its project is on.
  openLocalFile("C:\\chats\\i.html", "s1", wsl);
  assert.deepEqual(globalThis.__opened, [["page", "/work/a/i.html"], ["source", "i.html"], ["page", "C:\\chats\\i.html"]]);
});
