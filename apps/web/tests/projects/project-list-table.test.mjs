import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
  },
  replace: {
    "/components/ui/dropdown-menu.tsx": `
      import { createElement as h } from "react";
      export const DropdownMenu = ({ children }) => h("div", null, children);
      export const DropdownMenuTrigger = ({ children }) => children;
      export const DropdownMenuContent = ({ children, ...props }) => h("div", { role: "menu", ...props }, children);
      export const DropdownMenuItem = ({ children, onSelect, ...props }) =>
        h("button", { type: "button", role: "menuitem", onClick: () => onSelect?.(), ...props }, children);
      export const DropdownMenuSeparator = () => h("hr");
    `,
    "/components/ui/tooltip.tsx": "export const HoverTip = ({ children }) => children;",
    "/components/ui/disclosure-motion.tsx":
      "import { createElement as h } from 'react'; export const MotionDrawer = ({ open, children }) => (open ? h('div', { 'data-drawer': 'open' }, children) : null);",
    "/components/solar-icons/index.tsx":
      "import { createElement as h } from 'react'; export const SolarIcon = ({ name, motionPreset, size, ...props }) => h('i', { 'data-icon': name, ...props });",
    "/components/sidebar/projects/project-operation-dialog.tsx":
      "import { createElement as h } from 'react'; export const ProjectOperationDialog = ({ operation, project }) => h('div', { 'data-op': operation, 'data-project': project.id });",
    "/lib/net/ws/ws-request.ts":
      "export const wsRequest = async (...args) => globalThis.__tableWs(...args);",
    "/lib/nav/navigate.ts":
      "export const navigate = (url) => globalThis.__tableNav.push(url);",
    "/lib/keybindings/use-keybindings.ts": "export const useShortcutLabel = () => ''; export const useShortcutCaps = () => '';",
  },
});

installDom({ html: "<html><body></body></html>" });

const { createElement: h } = await import("react");
const { ProjectListTable } = await import("../../components/projects/project-list-table.tsx");

afterEach(() => {
  document.body.innerHTML = "";
  globalThis.__tableNav = [];
});

test("ProjectListTable renders Name/Sources/Updated, expands sessions, and triggers Open/New/Menu actions", async () => {
  globalThis.__tableNav = [];
  const calls = { open: [], settings: [], created: [], changed: [] };
  const requests = [];
  globalThis.__tableWs = async (action, payload) => {
    requests.push([action, payload]);
    if (action === "list_project_sessions") {
      return {
        project_id: payload.project_id,
        sessions: [{ id: "sess-1", title: "Fix parser", created_at: Math.floor(Date.now() / 1000) - 60 }],
      };
    }
    if (action === "rename_project") {
      return { ok: true, project: { id: payload.project_id, name: payload.name, path: "/repo/alpha", is_default: false, status: "active" } };
    }
    return null;
  };

  const now = Math.floor(Date.now() / 1000);
  const view = await render(h(ProjectListTable, {
    projects: [
      { id: "p1", name: "Alpha", path: "/repo/alpha", is_default: false, status: "active", source_folders: ["/extra/a"], updated_at: now - 120 },
      { id: "p2", name: "Beta", path: "/repo/beta", is_default: false, status: "active", updated_at: now - 3600 },
    ],
    chatCounts: { p1: 1, p2: 0 },
    latestByProject: new Map(),
    onOpenProject: (id) => calls.open.push(id),
    onOpenSettings: (id) => calls.settings.push(id),
    onNewSession: (id) => calls.created.push(id),
    onProjectChanged: (p) => calls.changed.push(p),
  }));

  const headers = [...view.container.querySelectorAll("th")].map((th) => th.textContent);
  assert.deepEqual(headers, ["Name", "Sources", "Updated", "Actions"]);
  assert.match(view.container.textContent, /1 folder/);

  // Expand Alpha sessions inline
  const expandBtn = view.container.querySelector('button[aria-label="Expand Alpha sessions"]');
  await view.act(() => expandBtn.click());
  assert.equal(requests[0][0], "list_project_sessions");
  assert.equal(requests[0][1].project_id, "p1");
  assert.match(view.container.textContent, /Fix parser/);

  // Clicking session navigates to /s/sess-1
  const sessBtn = [...view.container.querySelectorAll("button")].find((b) => b.textContent.includes("Fix parser"));
  await view.act(() => sessBtn.click());
  assert.deepEqual(globalThis.__tableNav, ["/s/sess-1"]);

  // Open & New session buttons
  const openBtn = [...view.container.querySelectorAll("button")].find((b) => b.textContent === "Open");
  const newBtn = [...view.container.querySelectorAll("button")].find((b) => b.textContent.includes("New session"));
  await view.act(() => openBtn.click());
  await view.act(() => newBtn.click());
  assert.deepEqual(calls.open, ["p1"]);
  assert.deepEqual(calls.created, ["p1"]);

  // Settings menu item
  const settingsItem = [...view.container.querySelectorAll('[role="menuitem"]')].find((b) => b.textContent.includes("Settings"));
  await view.act(() => settingsItem.click());
  assert.deepEqual(calls.settings, ["p1"]);

  // Remove menu item opens ProjectOperationDialog
  const removeItem = [...view.container.querySelectorAll('[role="menuitem"]')].find((b) => b.textContent.includes("Remove"));
  await view.act(() => removeItem.click());
  assert.equal(view.container.querySelector('[data-op="remove_project"]').getAttribute("data-project"), "p1");

  await view.unmount();
});
