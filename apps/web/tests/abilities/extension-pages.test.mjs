import assert from "node:assert/strict";
import { afterEach, describe, test } from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

const ICONS = ["PlugZapIcon", "PlusIcon", "SearchIcon", "XIcon", "FileTextIcon", "FolderCodeIcon", "FolderOpenIcon", "GraduationCapIcon"]
  .map((name) => `export const ${name} = () => null;`).join("\n");

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/components/animated-icons": ICONS,
    "@/lib/net/fetch-client": "export const jsonFetch = (...args) => globalThis.__jsonFetch(...args);",
    "@/lib/abilities/skills-store": [
      "export const useSkills = () => ({",
      "  skills: globalThis.__skills ?? [],",
      "  ready: true,",
      "  fetchSkills: () => {},",
      "  projectId: 'p1',",
      "  setProject: (id) => (globalThis.__projects ??= []).push(id),",
      "  createSkill: async () => {},",
      "  discoverySources: [],",
      "  discoverySuggested: [],",
      "  fetchDiscoverySources: async () => [],",
      "  fetchDiscoverySuggested: async () => [],",
      "  addDiscoverySource: async () => {},",
      "  removeDiscoverySource: async () => {},",
      "  browseDiscovery: async () => [],",
      "  installFromDiscovery: async () => '',",
      "  deleteSkill: async () => {},",
      "  toggleSkill: (name, enabled) => (globalThis.__toggled ??= []).push([name, enabled]),",
      "});",
      "export const skillQuery = ({ projectId, source }) => projectId ? `?project_id=${projectId}${source ? `&source=${source}` : ''}` : '';",
      "export const skillHref = (name, scope = {}) => `/skills/${name}${skillQuery(scope)}`;",
    ].join("\n"),
    "@/lib/files/files-shared": "export const useCurrentProject = () => globalThis.__project;",
    "@/lib/nav/shallow-nav": "export const pushPath = (path) => (globalThis.__pushed ??= []).push(path);",
  },
  replace: {
    "/components/ui/tooltip.tsx": "export const HoverTip = ({ children }) => children;",
    "/components/ui/dialog.tsx": [
      "export const Dialog = ({ open, children }) => open ? children : null;",
      "export const DialogContent = ({ children }) => children;",
      "export const DialogHeader = DialogContent;",
      "export const DialogTitle = DialogContent;",
      "export const DialogDescription = DialogContent;",
      "export const DialogFooter = DialogContent;",
    ].join("\n"),
    "/components/mcp/mcp-edit-dialog.tsx": "export const EditDialog = () => null;",
    "/components/routines/routines-list.tsx": "export const RoutinesList = (props) => { globalThis.__routinesProps = props; return 'the routines'; };",
    "/components/ui/confirm-dialog.tsx": "export const confirmAction = async () => true;",
  },
});
installDom();
// Radix Switch checks `closest("form")` results against HTMLFormElement.
globalThis.HTMLFormElement = window.HTMLFormElement;

const { createElement } = await import("react");
const { SkillsList } = await import("../../components/skills/skills-list.tsx");
const { SkillsPage } = await import("../../components/skills/skills-page.tsx");
const { McpPage } = await import("../../components/mcp/mcp-page.tsx");
const { forgetKept } = await import("../../lib/abilities/kept-read.ts");

const byLabel = (container, label) => container.querySelector(`[aria-label="${label}"]`);
const click = (view, node) => view.act(() => { node.dispatchEvent(new window.Event("click", { bubbles: true })); });
const flush = (view) => view.act(async () => { for (let i = 0; i < 6; i += 1) await Promise.resolve(); });

let view;
afterEach(async () => {
  await view?.unmount();
  view = null;
  globalThis.__toggled = [];
  forgetKept();
});

describe("Skills list switches", () => {
  const skills = [
    { name: "research/arxiv", path_segments: ["research", "arxiv"], leaf: "arxiv", enabled: true, description: "" },
    { name: "research/scholar", path_segments: ["research", "scholar"], leaf: "scholar", enabled: false, description: "" },
    { name: "write", enabled: false, description: "" },
  ];

  test("each switch names the skill or folder it turns on or off", async () => {
    globalThis.__skills = skills;
    view = await render(createElement(SkillsList));
    assert.ok(byLabel(view.container, "Enable write"));
    assert.ok(byLabel(view.container, "Enable research"), "a partly enabled folder offers to enable all");
    assert.ok(view.container.querySelector("[data-partial]"), "a partly enabled folder marks its count as partial");
    await click(view, view.container.querySelector("button[aria-expanded]"));
    assert.ok(byLabel(view.container, "Disable research/arxiv"));
    assert.ok(byLabel(view.container, "Enable research/scholar"));

    globalThis.__skills = skills.map((skill) => ({ ...skill, enabled: true }));
    await view.rerender(createElement(SkillsList, { externalFilter: "" }));
    assert.ok(byLabel(view.container, "Disable research"));
    assert.equal(view.container.querySelector("[data-partial]"), null, "a fully enabled folder clears the partial marker");
  });

  test("a project's skills are listed apart; one that is not trusted opens its text and has no switch", async () => {
    const project = [
      { name: "deploy", leaf: "deploy", description: "Ships it", source: "project", path: "/w/skills/deploy/SKILL.md", enabled: true, trusted: false },
      { name: "review", leaf: "review", description: "Reviews", source: "project", path: "/w/skills/review/SKILL.md", enabled: true, trusted: true },
    ];
    globalThis.__skills = [...skills, ...project];
    globalThis.__project = { id: "p1", name: "Site", path: "/w" };
    globalThis.__projects = [];
    globalThis.__pushed = [];
    view = await render(createElement(SkillsPage, { embedded: true }));
    assert.deepEqual(globalThis.__projects, ["p1"], "the list is read for the project of the chat");
    const section = view.container.querySelector("section");
    assert.match(section.textContent, /Skills of Site/);
    assert.match(section.textContent, /Not trusted/);
    assert.equal(byLabel(view.container, "Disable deploy"), null);
    assert.ok(byLabel(section, "Disable review"));
    const read = [...section.querySelectorAll("button")].find((el) => el.textContent.trim() === "Read and trust");
    await click(view, read);
    assert.deepEqual(globalThis.__pushed, ["/skills/deploy?project_id=p1&source=project"]);
    // The home project is no project.
    globalThis.__project = { id: "home", name: "Home", path: "/h", is_default: true };
    globalThis.__skills = skills;
    await view.rerender(createElement(SkillsPage, { embedded: true }));
    assert.deepEqual(globalThis.__projects, ["p1", ""]);
    assert.equal(view.container.querySelector("section"), null);
    globalThis.__project = undefined;
  });

  test("a folder switch toggles every skill in the folder; the toggle button only expands", async () => {
    globalThis.__skills = skills;
    globalThis.__toggled = [];
    view = await render(createElement(SkillsList));
    const toggle = view.container.querySelector("button[aria-expanded]");
    assert.equal(toggle.getAttribute("aria-expanded"), "false");
    await click(view, toggle);
    assert.equal(toggle.getAttribute("aria-expanded"), "true");
    assert.deepEqual(globalThis.__toggled, [], "expanding a folder changes no skill");
    await click(view, byLabel(view.container, "Enable research"));
    assert.deepEqual(globalThis.__toggled, [["research/arxiv", true], ["research/scholar", true]]);
  });

  test("SkillsPage respects controlled activeTab across remounts so CapabilitiesPage header stays in sync", async () => {
    globalThis.__skills = skills;
    const seen = [];
    view = await render(createElement(SkillsPage, {
      embedded: true,
      activeTab: "discovery",
      onTabChange: (tab) => seen.push(tab),
    }));
    const installedTab = view.container.querySelector('#skills-panel-tab-browse');
    const discoverTab = view.container.querySelector('#skills-panel-tab-discovery');
    assert.equal(discoverTab?.getAttribute("aria-selected"), "true");
    assert.equal(installedTab?.getAttribute("aria-selected"), "false");
    await click(view, installedTab);
    assert.deepEqual(seen, ["browse"]);
    await view.rerender(createElement(SkillsPage, {
      embedded: true,
      activeTab: "browse",
      onTabChange: (tab) => seen.push(tab),
    }));
    assert.equal(view.container.querySelector('#skills-panel-tab-browse')?.getAttribute("aria-selected"), "true");
  });
});

test("the Routines tab searches and imports routines", async () => {
  globalThis.__skills = [];
  view = await render(createElement(SkillsPage, { activeTab: "routines", onTabChange() {} }));
  assert.match(view.container.textContent, /the routines/);
  assert.equal(globalThis.__routinesProps.importing, false);
  await click(view, [...view.container.querySelectorAll("button")].find((node) => node.textContent.includes("Import a routine")));
  assert.equal(globalThis.__routinesProps.importing, true);
  assert.ok(![...view.container.querySelectorAll("button")].some((node) => node.textContent.includes("Add skill")));
});

describe("MCP page actions", () => {
  const server = { name: "linear", type: "remote", url: "https://mcp.linear.app", enabled: true, ready: true, tool_count: 2, tools: [] };

  test("a failed server action shows its message in an alert instead of doing nothing", async () => {
    const requests = [];
    globalThis.__jsonFetch = async (url, init = {}) => {
      requests.push([url, init.method ?? "GET"]);
      if (url === "/api/mcp/servers") return { servers: [server] };
      if (url.endsWith("/disable")) throw new Error("server did not start");
      return {};
    };
    view = await render(createElement(McpPage, { embedded: true }));
    await flush(view);
    assert.equal(view.container.querySelector('[role="alert"]'), null);
    const toggle = byLabel(view.container, "Disable linear");
    assert.ok(toggle, "the server switch names its target");
    await click(view, toggle);
    await flush(view);
    assert.deepEqual(requests.at(-1), ["/api/mcp/servers/linear/disable", "POST"]);
    const alert = view.container.querySelector('[role="alert"]');
    assert.ok(alert);
    assert.equal(alert.textContent, "server did not start");
  });

  test("a failed server list load says nothing and the list arrives on a quiet retry", async () => {
    let fail = true;
    globalThis.__jsonFetch = async (url) => {
      if (fail) throw new Error("worker unreachable");
      return url === "/api/mcp/servers" ? { servers: [server] } : {};
    };
    view = await render(createElement(McpPage, { embedded: true }));
    await flush(view);
    assert.equal(view.container.querySelector('[role="alert"]'), null);
    assert.doesNotMatch(view.container.textContent, /Loading|worker unreachable/);
    fail = false;
    for (let i = 0; i < 40 && !byLabel(view.container, "Disable linear"); i += 1) {
      await view.act(() => new Promise((resolve) => setTimeout(resolve, 50)));
    }
    assert.ok(byLabel(view.container, "Disable linear"), "the list shows once a read answers");
    assert.equal(view.container.querySelector('[role="alert"]'), null);
  });
});
