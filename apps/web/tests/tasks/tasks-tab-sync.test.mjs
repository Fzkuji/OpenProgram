// Domain 03 Tasks page regressions: TASK-09 (URL `?tab=` sync & inbox updates never snap back),
// TASK-18 (Inbox row icons aligned to 16px slot), TASK-21 (cold-load DelayedLoading).
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

const state = (globalThis.__tasksTabTest = {
  inbox: { loaded: true, items: [] },
  routerReplace: [],
  searchTab: null,
});

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "next/navigation": [
      "export const useRouter = () => ({",
      "  replace: (href, opts) => {",
      "    globalThis.__tasksTabTest.routerReplace.push([href, opts]);",
      "  },",
      "});",
      "export const useSearchParams = () => ({",
      "  get: (key) => (key === 'tab' ? globalThis.__tasksTabTest.searchTab : null),",
      "});",
    ].join("\n"),
    "@/lib/agents/pending-inbox": [
      "export const usePendingInbox = () => globalThis.__tasksTabTest.inbox;",
      "export const groupPending = (items) => ({ decide: items.filter((i) => i.kind === 'approval'), news: items.filter((i) => i.kind !== 'approval') });",
      "export const openPendingItem = () => {};",
    ].join("\n"),
    "@/components/scheduler/scheduler-page": [
      "import { createElement as h } from 'react';",
      "export const ScheduledTasks = ({ header }) => h('div', { 'data-view': 'scheduled' }, header({}));",
    ].join("\n"),
    "@/components/scheduler/scheduler-reads": [
      "export const TASKS_KEY = 'tasks';",
      "export const readTasks = async () => [];",
    ].join("\n"),
    "@/components/agents/agent-avatar": [
      "import { createElement as h } from 'react';",
      "export const AgentAvatarById = ({ agentId, size }) => h('span', { 'data-avatar': agentId, 'data-size': String(size) });",
    ].join("\n"),
  },
});
installDom({ pathname: "/tasks" });

const { createElement: h } = await import("react");
const { TasksPage } = await import("../../components/tasks/tasks-page.tsx");
const { TasksInbox } = await import("../../components/tasks/tasks-inbox.tsx");
const { ManagePageHeader } = await import("../../components/ui/manage-page.tsx");

const tabButton = (container, label) =>
  [...container.querySelectorAll('button[role="tab"]')].find((el) => el.textContent.includes(label));

afterEach(() => {
  document.body.innerHTML = "";
  window.localStorage.clear();
  state.routerReplace.length = 0;
  state.searchTab = null;
  state.inbox = { loaded: true, items: [] };
});

test("TASK-09: clicking Inbox from ?tab=scheduled updates URL and survives inbox item count changes", async () => {
  state.searchTab = "scheduled";
  state.inbox = { loaded: true, items: [] };
  const view = await render(h(TasksPage));
  try {
    assert.ok(view.container.querySelector('[data-view="scheduled"]'));

    await view.act(() => tabButton(view.container, "Inbox").click());
    assert.deepEqual(state.routerReplace, [["/tasks?tab=inbox", { scroll: false }]]);
    assert.equal(view.container.querySelector('[data-view="scheduled"]'), null, "switched to Inbox");

    // Background inbox update changes items.length BEFORE router.replace finishes updating searchParams:
    // asked is still "scheduled" (unchanged), so the user must NOT be snapped back to Scheduled.
    state.inbox = {
      loaded: true,
      items: [{ session_id: "s1", report_id: "r1", kind: "finding", title: "Report 1", body: "Hello", at: Date.now() / 1000, agent_id: "main", agent_name: "Main" }],
    };
    await view.rerender(h(TasksPage));
    assert.equal(view.container.querySelector('[data-view="scheduled"]'), null, "stays on Inbox after inbox update");

    // Once router.replace settles searchParams to ?tab=inbox, tab stays on Inbox.
    state.searchTab = "inbox";
    await view.rerender(h(TasksPage));
    assert.equal(view.container.querySelector('[data-view="scheduled"]'), null, "stays on Inbox after URL settles");
  } finally {
    await view.unmount();
  }
});

test("TASK-21: cold-loading TasksPage without ?tab= shows delayed skeleton instead of permanently blank page", async () => {
  state.searchTab = null;
  state.inbox = { loaded: false, items: [] };
  const view = await render(h(TasksPage));
  try {
    assert.equal(view.container.querySelector('[data-slot="delayed-loading"]'), null, "silent before 300ms delay");
    await view.act(() => new Promise((resolve) => setTimeout(resolve, 340)));
    assert.ok(view.container.querySelector('[data-slot="delayed-loading"]'), "renders DelayedLoading skeleton after 300ms");
  } finally {
    await view.unmount();
  }
});

test("TASK-18: TasksInbox uses 16px row icons aligned to ManageRow slot", async () => {
  const items = [
    { session_id: "s1", report_id: "r1", kind: "finding", title: "Scheduled item", body: "Done", at: 1700000000, task_id: "t1", agent_id: "main", agent_name: "Main" },
    { session_id: "s2", report_id: "r2", kind: "approval", title: "Agent item", body: "Approve?", at: 1700000001, agent_id: "scout", agent_name: "Scout" },
  ];
  const header = (parts) => h(ManagePageHeader, { title: "Tasks", ...parts });
  const view = await render(h(TasksInbox, { header, items }));
  try {
    const calendarSvg = view.container.querySelector('svg[aria-label="Scheduled task"]');
    assert.equal(calendarSvg.getAttribute("width"), "16");
    assert.equal(calendarSvg.getAttribute("height"), "16");
    const avatar = view.container.querySelector('[data-avatar="scout"]');
    assert.equal(avatar.getAttribute("data-size"), "16");
  } finally {
    await view.unmount();
  }
});
