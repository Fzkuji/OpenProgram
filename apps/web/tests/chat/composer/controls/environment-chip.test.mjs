// Composer EnvironmentChip: pick the device first on a draft chat (this
// computer, SSH/WSL/Docker environments, or connected paired computers with
// projects + "Add device…"), and keep it read-only once the session starts.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { installLoader } from "../../../_support/load.mjs";
import { installDom, render } from "../../../_support/dom.mjs";

installLoader({
  replace: {
    "/components/chat/top-bar/bound-chat.tsx":
      "export const useBoundChat = () => ({ sessionId: globalThis.envStore.currentSessionId, chatKey: 'draft-key' });",
    "/lib/session-store/index.ts": [
      "const listeners = new Set();",
      "export const useSessionStore = (selector) => {",
      "  const react = globalThis.__envReact;",
      "  return react.useSyncExternalStore((cb) => { listeners.add(cb); return () => listeners.delete(cb); }, () => selector(globalThis.envStore), () => selector(globalThis.envStore));",
      "};",
      "useSessionStore.getState = () => globalThis.envStore;",
      "export const __notifyEnvStore = () => { for (const fn of listeners) fn(); };",
    ].join("\n"),
    "/lib/net/ws/ws-request.ts": [
      "export const wsRequest = async (action, payload, reply) => {",
      "  globalThis.envRequests.push([action, payload, reply]);",
      "  return globalThis.envReplies[action]?.(payload) ?? null;",
      "};",
      "export const wsListen = () => () => {};",
      "export const wsFire = () => true;",
    ].join("\n"),
    "/components/ui/popover.tsx":
      "export const Popover = ({ children }) => children; export const PopoverTrigger = Popover; export const PopoverContent = Popover;",
    "/components/ui/tooltip.tsx":
      "export const HoverTip = ({ children }) => children; export const TipBody = () => null;",
    "/components/ui/folder-picker.tsx":
      "export const useFolderPicker = () => ({ pickFolder: async () => globalThis.envLocalPick?.() ?? null, folderPickerDialog: null, manualOpen: false });",
    "/components/machines/remote-folder-picker.tsx":
      "export const useRemoteFolderPicker = () => ({ pickRemoteFolder: async (m) => globalThis.envRemotePick?.(m) ?? null, remoteFolderDialog: null, remoteOpen: false });",
    "/components/solar-icons/index.tsx":
      "import { createElement } from 'react'; export const SolarIcon = ({ name, motionPreset, size, ...props }) => createElement('i', { 'data-icon': name, ...props });",
  },
});
installDom();

const React = await import("react");
globalThis.__envReact = React;
const { createElement: h } = React;
const { __notifyEnvStore } = await import("../../../../lib/session-store/index.ts");
const { EnvironmentChip } = await import("../../../../components/chat/composer/environment-row/chips/environment-chip.tsx");
const { useMachines } = await import("../../../../lib/machines/store.ts");
const { forgetProjectLists } = await import("../../../../lib/projects/list-projects.ts");

const LOCAL = {
  id: "local",
  name: "This computer",
  enabled: true,
  system: "macos",
  status: { state: "connected" },
  connection: { kind: "local", label: "", where: "", known: true },
  shell: { remote_files: false, instance_scope: "machine" },
};
const BOX = {
  id: "box",
  name: "Build box",
  enabled: true,
  system: "linux",
  status: { state: "connected" },
  connection: { kind: "ssh", label: "SSH", where: "me@box", known: true },
  shell: { remote_files: true, instance_scope: "machine" },
};
const FRESH = {
  id: "fresh",
  name: "Fresh box",
  enabled: true,
  system: "linux",
  status: { state: "connected" },
  connection: { kind: "ssh", label: "SSH", where: "me@fresh", known: true },
  shell: { remote_files: true, instance_scope: "machine" },
};
const OFFLINE = {
  id: "down",
  name: "Offline box",
  enabled: true,
  system: "linux",
  status: { state: "disconnected" },
  connection: { kind: "ssh", label: "SSH", where: "me@down", known: true },
  shell: { remote_files: true, instance_scope: "machine" },
};
const LEGION = {
  id: "legion",
  name: "Legion",
  enabled: true,
  system: "windows",
  status: { state: "connected" },
  connection: {
    kind: "openprogram",
    label: "OpenProgram",
    where: "https://openprogram-legion.taila8b168.ts.net",
    known: true,
  },
};
const OMEN = {
  id: "omen",
  name: "OMEN",
  enabled: true,
  system: "windows",
  status: { state: "connected" },
  connection: {
    kind: "openprogram",
    label: "OpenProgram",
    where: "https://openprogram-omen.taila8b168.ts.net",
    known: true,
  },
};

const BASE_PROJECTS = [
  { id: "home", name: "Home", path: "/home/me", is_default: true },
  { id: "far", name: "Far", path: "/srv/far", is_default: false, machine_id: "box" },
  { id: "@legion/repo", name: "LegionRepo", path: "C:\\work\\repo", is_default: false, machine_id: "legion" },
  { id: "@omen/repo", name: "OmenRepo", path: "C:\\work\\omen", is_default: false, machine_id: "omen" },
];

function setup({
  sessionId = null,
  current = null,
  pendingProject = null,
  machines = [LOCAL],
  projects = BASE_PROJECTS,
  replies = {},
  remotePick = null,
} = {}) {
  forgetProjectLists();
  let serverProjects = [...projects];
  globalThis.envRequests = [];
  globalThis.envRemotePick = remotePick;
  globalThis.envLocalPick = null;
  globalThis.envStore = {
    currentSessionId: sessionId,
    pendingProjectsByChat: pendingProject ? { "draft-key": pendingProject } : {},
    setPendingProject: (key, id) => {
      globalThis.envStore = {
        ...globalThis.envStore,
        pendingProjectsByChat: { ...globalThis.envStore.pendingProjectsByChat, [key]: id },
      };
      __notifyEnvStore();
    },
  };
  useMachines.setState({ items: machines, kinds: [], wsl: [], loaded: true });
  globalThis.envReplies = {
    list_projects: () => ({ projects: serverProjects, current_project_id: current, session_id: sessionId }),
    create_project: (payload) => {
      const created = {
        id: `created-${payload.machine_id}`,
        name: payload.path.split("/").pop() || "App",
        path: payload.path,
        is_default: false,
        machine_id: payload.machine_id,
      };
      serverProjects = [...serverProjects, created];
      return { ok: true, project: created };
    },
    ...replies,
  };
}

afterEach(() => {
  document.body.innerHTML = "";
  forgetProjectLists();
});

test("draft EnvironmentChip switches between this computer, remote SSH hosts, and connected paired computers, while disabling offline devices", async () => {
  setup({ machines: [LOCAL, BOX, OFFLINE, LEGION] });
  const view = await render(h(EnvironmentChip));

  const chip = view.container.querySelector("[data-environment-chip]");
  assert.equal(chip.hasAttribute("data-technical"), false, "visible in simple view when other devices exist");
  assert.match(chip.textContent, /This computer/);

  const choices = [...view.container.querySelectorAll("button[data-machine-choice]")];
  assert.deepEqual(
    choices.map((b) => b.getAttribute("data-machine-choice")),
    ["local", "box", "down", "legion"],
  );
  assert.equal(view.container.querySelector('button[data-machine-choice="down"]').disabled, true);
  assert.ok(view.container.querySelector('a[href="/settings/machines"]'), "Add device… lives in the device menu");

  // Switch to Build box -> binds draft to Build box's existing project
  await view.act(() => view.container.querySelector('button[data-machine-choice="box"]').click());
  assert.equal(globalThis.envStore.pendingProjectsByChat["draft-key"], "far");
  assert.match(view.container.querySelector("[data-environment-chip]").textContent, /Build box/);

  // Switch to paired OpenProgram computer Legion -> binds draft to @legion/repo
  await view.act(() => view.container.querySelector('button[data-machine-choice="legion"]').click());
  assert.equal(globalThis.envStore.pendingProjectsByChat["draft-key"], "@legion/repo");
  assert.match(view.container.querySelector("[data-environment-chip]").textContent, /Legion/);

  // Switch back to This computer -> binds draft back to Home
  await view.act(() => view.container.querySelector('button[data-machine-choice="local"]').click());
  assert.equal(globalThis.envStore.pendingProjectsByChat["draft-key"], "home");
  assert.match(view.container.querySelector("[data-environment-chip]").textContent, /This computer/);

  await view.unmount();
});

test("selecting a zero-project environment device opens its folder picker directly and creates+binds the project; cancelling leaves the draft unchanged", async () => {
  const pickedFor = [];
  setup({
    machines: [LOCAL, FRESH],
    projects: [{ id: "home", name: "Home", path: "/home/me", is_default: true }],
    remotePick: (machine) => {
      pickedFor.push(machine.id);
      return pickedFor.length === 1 ? null : "/srv/new-app";
    },
  });
  const view = await render(h(EnvironmentChip));

  // Cancel first -> stays on This computer, no create_project request
  await view.act(() => view.container.querySelector('button[data-machine-choice="fresh"]').click());
  assert.deepEqual(pickedFor, ["fresh"]);
  assert.equal(globalThis.envStore.pendingProjectsByChat["draft-key"], undefined);
  assert.equal(globalThis.envRequests.some(([a]) => a === "create_project"), false);

  // Pick a folder -> creates project on Fresh box and binds draft
  await view.act(() => view.container.querySelector('button[data-machine-choice="fresh"]').click());
  assert.deepEqual(pickedFor, ["fresh", "fresh"]);
  const create = globalThis.envRequests.find(([a]) => a === "create_project");
  assert.deepEqual(create[1], { path: "/srv/new-app", machine_id: "fresh", session_id: "" });
  assert.equal(globalThis.envStore.pendingProjectsByChat["draft-key"], "created-fresh");
  assert.match(view.container.querySelector("[data-environment-chip]").textContent, /Fresh box/);

  await view.unmount();
});

test("single-device healthy local draft keeps data-technical for simple view; frozen session keeps EnvironmentChip read-only", async () => {
  setup({
    machines: [LOCAL],
    projects: [{ id: "home", name: "Home", path: "/home/me", is_default: true }],
  });
  const draftView = await render(h(EnvironmentChip));
  assert.equal(
    draftView.container.querySelector("[data-environment-chip]").hasAttribute("data-technical"),
    true,
    "single local computer stays hidden under simple view",
  );
  await draftView.unmount();

  setup({
    sessionId: "s1",
    current: "far",
    machines: [LOCAL, BOX],
    projects: BASE_PROJECTS,
  });
  const frozenView = await render(h(EnvironmentChip));
  assert.equal(frozenView.container.querySelector("button[data-machine-choice]"), null, "frozen session cannot switch devices");
  assert.equal(frozenView.container.querySelector('a[href="/settings/machines"]'), null);
  assert.match(frozenView.container.textContent, /Set by project Far/);
  await frozenView.unmount();
});

test("long remote URLs stack below the device name as compact hosts so device names are never squeezed in draft or frozen menus", async () => {
  setup({ machines: [LOCAL, BOX, LEGION, OMEN] });
  const draftView = await render(h(EnvironmentChip));

  // Local row has no secondary address and remains single-line.
  const localRow = draftView.container.querySelector('button[data-machine-choice="local"]');
  assert.doesNotMatch(localRow.className, /\bitems-start\b/, "local row stays single-line");
  assert.equal(localRow.querySelector("[data-machine-name]")?.textContent, "This computer");
  assert.equal(localRow.querySelector("[data-machine-where]"), null);

  // Paired remote rows with long Tailscale HTTPS URLs stack name over compact host.
  for (const [id, expectedName, expectedHost, rawUrl] of [
    ["legion", "Legion", "openprogram-legion.taila8b168.ts.net", LEGION.connection.where],
    ["omen", "OMEN", "openprogram-omen.taila8b168.ts.net", OMEN.connection.where],
  ]) {
    const row = draftView.container.querySelector(`button[data-machine-choice="${id}"]`);
    const nameEl = row.querySelector("[data-machine-name]");
    const whereEl = row.querySelector("[data-machine-where]");
    assert.match(row.className, /\bitems-start\b/, `${id} row uses two-line alignment`);
    assert.ok(nameEl && whereEl, `${id} renders both name and address lines`);
    assert.equal(nameEl.parentElement, whereEl.parentElement);
    assert.match(nameEl.parentElement.className, /\bflex-col\b/, `${id} stacks address below name`);
    assert.match(nameEl.parentElement.className, /\bmin-w-0\b/);
    assert.equal(nameEl.textContent, expectedName);
    assert.equal(nameEl.getAttribute("data-tip"), expectedName);
    assert.equal(whereEl.textContent, expectedHost);
    assert.equal(whereEl.getAttribute("data-tip"), rawUrl);
    assert.match(whereEl.className, /\btext-fs-xs\b/);
  }

  // SSH non-URL target stays intact on the second line.
  const boxWhere = draftView.container.querySelector('button[data-machine-choice="box"] [data-machine-where]');
  assert.equal(boxWhere?.textContent, "me@box");
  assert.equal(boxWhere?.getAttribute("data-tip"), "me@box");
  await draftView.unmount();

  // Frozen remote session uses the exact same stacked layout and host compaction.
  setup({
    sessionId: "s-legion",
    current: "@legion/repo",
    machines: [LOCAL, LEGION],
    projects: BASE_PROJECTS,
  });
  const frozenRemote = await render(h(EnvironmentChip));
  const frozenRow = frozenRemote.container.querySelector('[data-frozen-machine="legion"]');
  assert.ok(frozenRow, "frozen row marks bound machine id");
  assert.match(frozenRow.className, /\bitems-start\b/);
  const frozenName = frozenRow.querySelector("[data-machine-name]");
  const frozenWhere = frozenRow.querySelector("[data-machine-where]");
  assert.match(frozenName.parentElement.className, /\bflex-col\b/);
  assert.equal(frozenName.textContent, "Legion");
  assert.equal(frozenWhere.textContent, "openprogram-legion.taila8b168.ts.net");
  assert.equal(frozenWhere.getAttribute("data-tip"), LEGION.connection.where);
  await frozenRemote.unmount();

  // Frozen local session remains single-line without a subtitle.
  setup({
    sessionId: "s-local",
    current: "home",
    machines: [LOCAL, LEGION],
    projects: BASE_PROJECTS,
  });
  const frozenLocal = await render(h(EnvironmentChip));
  const frozenLocalRow = frozenLocal.container.querySelector('[data-frozen-machine="local"]');
  assert.doesNotMatch(frozenLocalRow.className, /\bitems-start\b/);
  assert.equal(frozenLocalRow.querySelector("[data-machine-name]")?.textContent, "This computer");
  assert.equal(frozenLocalRow.querySelector("[data-machine-where]"), null);
  await frozenLocal.unmount();
});
