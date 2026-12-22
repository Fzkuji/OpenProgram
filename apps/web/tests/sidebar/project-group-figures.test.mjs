import assert from "node:assert/strict";
import test from "node:test";
import { parseHTML } from "linkedom";

import "../_support/linkedom-react19.mjs";
import { installLoader, STUBS } from "../_support/load.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/components/projects/project-icon": "export const ProjectIcon = () => null;",
    "@/components/solar-icons": "export const SolarIcon = () => null;",
    "@/components/solar-icons/solar-icon": "export const SolarIcon = () => null;",
    "@/components/machines/machine-icon": "export const MachineIcon = () => null;",
    "@/lib/machines/store": [
      "export const LOCAL_ID = 'local';",
      "export const ensureMachines = async () => {};",
      "export const findMachine = () => null;",
      "export const useMachines = (sel) => sel({ items: [] });",
    ].join("\n"),
    "@/lib/motion/while-seen": [
      "export const STEPS_A_SECOND = 12;",
      "export const TURN = [];",
      "export const moveWhileSeen = () => () => {};",
    ].join("\n"),
  },
});

const { act, createElement } = await import("react");
const { createRoot } = await import("react-dom/client");
const { GroupHeading } = await import("../../components/sidebar/sessions/group-heading.tsx");
const { ProjectGroupHeader } = await import("../../components/sidebar/sessions/project-group-header.tsx");
const { groupCounts } = await import("../../components/sidebar/sessions/state-dot.tsx");

function withDom(run) {
  const { window } = parseHTML("<html><body></body></html>");
  const prev = {
    window: globalThis.window,
    document: globalThis.document,
    HTMLElement: globalThis.HTMLElement,
    Node: globalThis.Node,
    IS_REACT_ACT_ENVIRONMENT: globalThis.IS_REACT_ACT_ENVIRONMENT,
  };
  Object.assign(globalThis, {
    window,
    document: window.document,
    HTMLElement: window.HTMLElement,
    Node: window.Node,
    IS_REACT_ACT_ENVIRONMENT: true,
  });
  const host = window.document.createElement("div");
  window.document.body.append(host);
  const root = createRoot(host);
  return Promise.resolve()
    .then(() => run(host, root))
    .finally(async () => {
      await act(async () => root.unmount());
      host.remove();
      Object.assign(globalThis, prev);
    });
}

const baseProjectProps = {
  name: "OpenProgram",
  path: "/work/openprogram",
  collapsed: false,
  onToggle: () => {},
  onNewSession: () => {},
  newSessionTitle: "New session",
  dragProps: {},
  onMove: () => {},
  reorderHint: "Drag to reorder",
  menuTrigger: null,
};

test("groupCounts counts running and needs_input chats while leaving failed/unread to state", () => {
  const rows = [
    { id: "r1", title: "r1" },
    { id: "r2", title: "r2", unread: true },
    { id: "w1", title: "w1", status: "needs_input" },
    { id: "w2", title: "w2", status: "needs_input" },
    { id: "f1", title: "f1", status: "failed", unread: true },
    { id: "u1", title: "u1", unread: true },
    { id: "a1", title: "a1", status: "needs_input", archived: true },
  ];
  const running = new Set(["r1", "r2", "w1", "a1"]);
  // w1 is both running and needs_input: activityState ranks needs_input above working.
  assert.deepEqual(groupCounts(rows, running), { running: 2, attention: 2 });
  assert.deepEqual(groupCounts([{ id: "f1", title: "f1", status: "failed", unread: true }], new Set()), { running: 0, attention: 0 });
});

test("ProjectGroupHeader matches GroupHeading trailing figure geometry (diameter 7 / 9px ring, 4px + 8px gaps)", async () => {
  await withDom(async (host, root) => {
    await act(async () => {
      root.render(createElement("div", null,
        createElement(GroupHeading, {
          machineId: "local",
          icon: null,
          name: "This computer",
          count: 210,
          running: 2,
          attention: 1,
          collapsed: false,
          onToggle: () => {},
        }),
        createElement(ProjectGroupHeader, {
          ...baseProjectProps,
          count: 210,
          running: 2,
          attention: 1,
          state: "needs_input",
        }),
      ));
    });

    const headingEnd = host.querySelector("[data-group-heading] [data-flip-end]");
    const projectEnd = host.querySelector("[data-project-header] [data-flip-end]");
    assert.ok(headingEnd, "GroupHeading renders a trailing [data-flip-end] cluster");
    assert.ok(projectEnd, "ProjectGroupHeader renders a trailing [data-flip-end] cluster");
    assert.equal(host.querySelectorAll("[data-project-header] [data-flip-end]").length, 1);

    for (const token of ["flex", "shrink-0", "items-center", "gap-[8px]", "text-fs-xs", "leading-[16px]", "text-text-muted"]) {
      assert.ok(headingEnd.className.includes(token), `GroupHeading missing ${token}`);
      assert.ok(projectEnd.className.includes(token), `ProjectGroupHeader missing ${token}`);
    }
    assert.doesNotMatch(projectEnd.className, /mr-\[-4px\]/);

    const machineAttn = headingEnd.querySelector('[data-machine-attention="1"]');
    const projectAttn = projectEnd.querySelector('[data-project-attention="1"]');
    assert.ok(machineAttn && projectAttn);
    assert.equal(projectAttn.textContent, "1");
    assert.equal(projectAttn.getAttribute("data-tip"), machineAttn.getAttribute("data-tip"));
    assert.equal(projectAttn.className, machineAttn.className);
    assert.equal(projectAttn.firstElementChild.style.width, "7px");
    assert.equal(projectAttn.firstElementChild.style.height, "7px");

    const machineRun = headingEnd.querySelector('[data-machine-running="2"]');
    const projectRun = projectEnd.querySelector('[data-project-running="2"]');
    assert.ok(machineRun && projectRun);
    assert.equal(projectRun.textContent, "2");
    assert.equal(projectRun.getAttribute("data-tip"), machineRun.getAttribute("data-tip"));
    assert.equal(projectRun.className, machineRun.className);
    assert.equal(projectRun.firstElementChild.style.width, "9px");
    assert.equal(projectRun.firstElementChild.style.height, "9px");
    assert.equal(projectRun.firstElementChild.style.width, machineRun.firstElementChild.style.width);

    const projectCount = projectEnd.querySelector("[data-project-count]");
    assert.ok(projectCount);
    assert.equal(projectCount.textContent, "210");
  });
});

test("ProjectGroupHeader shows 7px failed/unread dot when running and attention are zero, and hides cluster on menuOpen", async () => {
  await withDom(async (host, root) => {
    await act(async () => {
      root.render(createElement(ProjectGroupHeader, {
        ...baseProjectProps,
        count: 5,
        running: 0,
        attention: 0,
        state: "failed",
      }));
    });
    let end = host.querySelector("[data-project-header] [data-flip-end]");
    assert.ok(end);
    let dot = end.querySelector('[role="img"]');
    assert.ok(dot, "failed dot renders when running and attention are 0");
    assert.equal(dot.style.width, "7px");
    assert.equal(dot.style.height, "7px");
    assert.equal(dot.getAttribute("aria-label"), "sidebar.failed");
    assert.equal(end.querySelector("[data-project-count]").textContent, "5");
    assert.equal(end.style.opacity, "");

    await act(async () => {
      root.render(createElement(ProjectGroupHeader, {
        ...baseProjectProps,
        count: 3,
        running: 0,
        attention: 0,
        state: "unread",
        menuOpen: true,
      }));
    });
    end = host.querySelector("[data-project-header] [data-flip-end]");
    dot = end.querySelector('[role="img"]');
    assert.ok(dot, "unread dot renders when running and attention are 0");
    assert.equal(dot.style.width, "7px");
    assert.equal(dot.style.height, "7px");
    assert.equal(dot.getAttribute("aria-label"), "sidebar.unread");
    assert.equal(end.style.opacity, "0");

    await act(async () => {
      root.render(createElement(ProjectGroupHeader, {
        ...baseProjectProps,
        count: 0,
        running: 0,
        attention: 0,
      }));
    });
    assert.equal(host.querySelector("[data-project-header] [data-flip-end]"), null);
  });
});
