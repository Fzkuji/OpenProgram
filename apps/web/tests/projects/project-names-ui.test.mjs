// Same-named projects are told apart in every list that chooses one: by the
// computer each is on, and on one computer by the parent folder.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "next/link": "import { createElement as h } from 'react'; export default ({ children, href, scroll, ...props }) => h('a', { href, ...props }, children);",
  },
  replace: {
    "/components/ui/dropdown-menu.tsx": `
      import { createElement as h } from "react";
      export const DropdownMenu = ({ children }) => h("div", null, children);
      export const DropdownMenuTrigger = ({ children }) => children;
      export const DropdownMenuContent = ({ children, sideOffset, alignOffset, onCloseAutoFocus, ...props }) => h("div", { role: "menu", ...props }, children);
      export const DropdownMenuItem = ({ children, onSelect, ...props }) =>
        h("button", { type: "button", role: "menuitem", onClick: () => onSelect?.(), ...props }, children);
      export const DropdownMenuSeparator = () => h("hr");
      export const DropdownMenuSub = ({ children }) => h("div", null, children);
      export const DropdownMenuSubContent = ({ children, ...props }) => h("div", { role: "menu", ...props }, children);
      export const DropdownMenuSubTrigger = ({ children, ...props }) => h("div", { role: "menuitem", ...props }, children);
    `,
    "/components/solar-icons/index.tsx":
      "import { createElement as h } from 'react'; export const SolarIcon = ({ name, motionPreset, size, fit, ...props }) => h('i', { 'data-icon': name, ...props });",
    "/components/animated-icons/index.tsx":
      "import { createElement as h, forwardRef } from 'react'; const Icon = forwardRef((props, _ref) => h('i', props)); export const GalleryVerticalEndIcon = Icon; export const PanelLeftCloseIcon = Icon; export const PanelLeftOpenIcon = Icon; export const BellIcon = Icon; export const MessageCircleIcon = Icon; export const SearchIcon = Icon; export const XIcon = Icon;",
    "/components/ui/tooltip.tsx": "export const HoverTip = ({ children }) => children; export const TipBody = () => null;",
    "/components/ui/popover.tsx": "export const Popover = ({ children }) => children; export const PopoverAnchor = Popover; export const PopoverContent = () => null;",
    "/components/ui/section-slide.tsx": "export const SectionSlide = ({ children }) => children; export const useSectionEnter = () => ({});",
    "/components/ui/sliding-thumb.tsx": "export const SlidingThumb = () => null;",
    "/components/machines/open-folder-on.tsx":
      "export const MachineChoiceRows = () => null; export const useOpenFolderOn = () => ({ pickFolder: async () => null, openOn: async () => null, dialogs: null, dialogOpen: false });",
    "/components/sidebar/projects/project-editor.tsx": "export const ProjectEditor = () => null;",
    "/components/chats/chats-page.tsx":
      "import { createElement as h } from 'react'; export const ChatsPage = (props) => { globalThis.__chatsPageProps = props; return h('div', { 'data-chats-page': '' }); };",
    "/components/workbench/project-workbenches.tsx": "export const ProjectWorkbenches = () => null;",
    "/components/memory/index.ts": "export const MemoryPage = () => null;",
    "/components/projects/permissions-section.tsx": "export const PermissionsSection = () => null;",
    "/components/projects/computer-use-apps-section.tsx": "export const ComputerUseAppsSection = () => null;",
    "/components/projects/project-config-section.tsx": "export const ProjectConfigSection = () => null;",
    "/lib/projects/project-logo.ts":
      "export const useProjectLogoCapabilities = () => ({ capabilities: { available: false, models: [] } }); export const generateAllProjectLogos = async () => ({}); export const generateProjectLogo = async () => ({});",
    "/lib/net/ws/changes.ts": "export const onReconnected = () => () => {}; export const useChanged = () => {};",
    "/lib/net/ws/ws-request.ts":
      "export const wsRequest = async (action) => (action === 'list_projects' ? (globalThis.__projectsReply?.() ?? null) : null); export const wsListen = () => () => {}; export const wsFire = () => true;",
    "/lib/session-store/index.ts":
      "export const useSessionStore = (selector) => selector(globalThis.__testSessionStore ?? { conversations: {}, archivedCount: 0, archivedLoaded: true }); useSessionStore.subscribe = () => () => {}; useSessionStore.getState = () => (globalThis.__testSessionStore ?? { conversations: {}, archivedCount: 0, archivedLoaded: true });",
    "/lib/keybindings/use-keybindings.ts": "export const useShortcutLabel = () => ''; export const useShortcutCaps = () => '';",
  },
});

installDom({ html: "<html><body></body></html>" });

const { createElement: h } = await import("react");
const { useMachines } = await import("../../lib/machines/store.ts");
const { machineNamePrefixes } = await import("../../lib/projects/duplicate-names.ts");
const { forgetProjectLists } = await import("../../lib/projects/list-projects.ts");
const { RecentsFilter } = await import("../../components/sidebar/sessions/recents-filter.tsx");
const { ConvMenu, BulkConvMenu } = await import("../../components/sidebar/sessions/conv-menu.tsx");
const { ProjectsPage } = await import("../../components/projects/projects-page.tsx");

const LOCAL = {
  id: "local",
  name: "This computer",
  enabled: true,
  status: { state: "connected" },
  connection: { kind: "local", label: "", where: "", known: true },
  shell: { remote_files: false, instance_scope: "machine" },
};
const STUDIO = {
  id: "mac-studio",
  name: "Mac Studio",
  enabled: true,
  status: { state: "connected" },
  connection: { kind: "openprogram", label: "OpenProgram", where: "https://studio.local", known: true },
  shell: { remote_files: true, instance_scope: "machine" },
};

afterEach(() => {
  document.body.innerHTML = "";
  forgetProjectLists();
  globalThis.__chatsPageProps = undefined;
});

const PROJECTS = [
  { id: "home", name: "Home", path: "/Users/me", is_default: true, session_count: 0, status: "active" },
  { id: "l1", name: "OpenProgram", path: "/Users/me/Work/OpenProgram", is_default: false, machine_id: "local", session_count: 0, status: "active" },
  { id: "l2", name: "OpenProgram", path: "/Users/me/Lab/OpenProgram", is_default: false, machine_id: "local", session_count: 0, status: "active" },
  { id: "r1", name: "OpenProgram", path: "/Users/studio/Code/OpenProgram", is_default: false, machine_id: "mac-studio", session_count: 0, status: "active" },
  // A peer of the mesh: Settings does not list it, its projects carry its name.
  { id: "@node-9/p1", name: "OpenProgram", path: "/srv/OpenProgram", is_default: false, machine_id: "node-9", machine_name: "Linux Rig", session_count: 0, status: "active" },
];
const LOCAL_ONLY = PROJECTS.slice(0, 3);
const parents = machineNamePrefixes(PROJECTS);
const targets = (projects) => projects.map((project) => ({ ...project, parent: parents.get(project.id) }));
const noop = () => {};
/** The text of a menu from one computer's label to the next, by the label. */
const groups = (root) => Object.fromEntries([...root.querySelectorAll("[data-project-machine]")]
  .map((each) => [each.getAttribute("data-project-machine"), each.textContent]));

test("the Project filter lists projects under their computers, with the parent folder of same-named ones", async () => {
  useMachines.setState({ items: [LOCAL, STUDIO], kinds: [], loaded: true });
  const view = await render(h(RecentsFilter, { projects: PROJECTS, parents }));
  assert.match(view.container.textContent,
    /This computer.*Home.*Lab \/ OpenProgram.*Work \/ OpenProgram.*Mac Studio(?!offline)OpenProgram.*Linux Rig(?!offline)OpenProgram/);
  assert.doesNotMatch(view.container.textContent, /Code \/|srv \/|node-9/);
  await view.unmount();
});

test("the Project filter names no computer while every project is on this one", async () => {
  useMachines.setState({ items: [LOCAL, STUDIO], kinds: [], loaded: true });
  const view = await render(h(RecentsFilter, { projects: LOCAL_ONLY, parents }));
  assert.match(view.container.textContent, /Work \/ OpenProgram/);
  assert.doesNotMatch(view.container.textContent, /This computer|Mac Studio/);
  await view.unmount();
});

test("Move to project lists its targets the same way, for one chat and for a selection", async () => {
  useMachines.setState({ items: [LOCAL, { ...STUDIO, status: { state: "disconnected" } }], kinds: [], loaded: true });
  const moved = [];
  const single = await render(h(ConvMenu, {
    conv: { id: "s1", title: "Test" }, projects: targets(PROJECTS), onMoveToProject: (id) => moved.push(id),
    onRename: noop, onAutoRename: noop, onTogglePin: noop, onToggleArchive: noop, onCopyLink: noop, onExport: noop, onDelete: noop, onClose: noop,
  }));
  assert.deepEqual(groups(single.container), {
    local: "This computerHomeWork / OpenProgramLab / OpenProgram",
    "mac-studio": "Mac StudioofflineOpenProgram",
    "node-9": "Linux RigOpenProgram",
  });
  await single.act(() => single.container.querySelector('[data-project-machine="mac-studio"] button').click());
  assert.deepEqual(moved, ["r1"]);
  await single.unmount();

  const bulk = await render(h(BulkConvMenu, {
    count: 2, projects: targets(LOCAL_ONLY), onMoveToProject: noop, onArchive: noop, onDelete: noop, onClear: noop, onClose: noop,
  }));
  assert.deepEqual(groups(bulk.container), {}, "no computer is named while every target is on this one");
  assert.match(bulk.container.textContent, /Work \/ OpenProgram/);
  await bulk.unmount();
});

test("the Projects page marks same-named projects, and offers a project's chats only the projects its OpenProgram keeps", async () => {
  useMachines.setState({ items: [LOCAL, STUDIO], kinds: [], loaded: true });
  globalThis.__projectsReply = () => ({ projects: PROJECTS, current_project_id: "l1", session_id: null });
  const view = await render(h(ProjectsPage, { initialTab: "chats" }));
  const rail = () => view.container.querySelector("#projects-rail");
  for (const badge of ["This computer · Work", "This computer · Lab", "Mac Studio", "Linux Rig"]) assert.ok(rail().textContent.includes(badge), badge);
  assert.doesNotMatch(rail().textContent, /node-9/);

  const offered = () => (globalThis.__chatsPageProps?.projects ?? []).map((project) => project.name);
  const row = (badge) => [...rail().querySelectorAll("button")].find((each) => each.textContent.includes(badge));
  await view.act(() => row("Mac Studio").click());
  // A project on an SSH host is kept here: its chats move between it and this computer's projects.
  assert.deepEqual(offered(), ["Home", "Work / OpenProgram", "Lab / OpenProgram", "OpenProgram · Mac Studio"]);
  await view.act(() => row("Linux Rig").click());
  assert.deepEqual(offered(), ["OpenProgram · Linux Rig"]);
  await view.unmount();
});
