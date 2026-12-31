// The Tasks page's Scheduled tab: a failed load says nothing and is read again quietly, an
// empty list offers suggestions that prefill the create form, and every
// row action names its task.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { installLoader, STUBS } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

installLoader({
  stubs: {
    "next/dynamic": "export default () => () => null;",
    "next/link": "import { createElement } from 'react'; export default ({ href, children, prefetch, ...props }) => createElement('a', { href, ...props }, children);",
    "@/lib/i18n": STUBS.i18n,
  },
  replace: {
    "/components/ui/dialog.tsx": "export const Dialog = ({ open, children }) => (open ? children : null); export const DialogContent = ({ children }) => children; export const DialogHeader = DialogContent; export const DialogTitle = DialogContent; export const DialogDescription = DialogContent; export const DialogFooter = DialogContent;",
    "/components/ui/select.tsx": [
      "import { createElement as h } from 'react';",
      "export const SimpleSelect = ({ label, value, options, onValueChange }) => h('select', { 'aria-label': label, value, onChange: (e) => onValueChange(e.target.value) }, options.map((o) => h('option', { key: o.value, value: o.value }, o.label)));",
    ].join("\n"),
  },
});
installDom();

const { createElement: h } = await import("react");
const { ScheduledTasks } = await import("../../../components/scheduler/scheduler-page.tsx");
const { ManagePageHeader } = await import("../../../components/ui/manage-page.tsx");
// The Tasks page hands the tab its header; the tab adds its toolbar and actions.
const header = (parts) => h(ManagePageHeader, { title: "Tasks", ...parts });
const SchedulerPage = () => h(ScheduledTasks, { header });
const { forgetKept } = await import("../../../lib/abilities/kept-read.ts");
const { prefetchScheduler } = await import("../../../components/scheduler/scheduler-reads.ts");

const json = (status, body) => ({ ok: status >= 200 && status < 300, status, json: async () => body });

function stubFetch(routes) {
  const calls = [];
  globalThis.fetch = async (url, init = {}) => {
    calls.push([url, init.method ?? "GET"]);
    for (const [prefix, answer] of routes) if (url.startsWith(prefix)) return answer(url, init);
    return json(404, {});
  };
  return calls;
}

const settle = () => new Promise((resolve) => setTimeout(resolve, 0));
const button = (container, name) =>
  [...container.querySelectorAll("button")].find((el) => el.getAttribute("aria-label") === name || el.textContent.trim() === name);

afterEach(() => { document.body.innerHTML = ""; forgetKept(); });

test("a failed task load shows no notice and the list arrives on a quiet retry", async () => {
  let fail = true;
  stubFetch([
    ["/api/scheduler/tasks", () => (fail ? json(500, { error: "boom" }) : json(200, [{ id: "1", title: "Daily brief", type: "recurring", enabled: true, prompt: "p", cron: "0 8 * * 1-5", memory_refs: [] }]))],
    ["/api/memory/refs", () => json(200, [])],
  ]);
  const view = await render(h(SchedulerPage));
  await view.act(settle);
  assert.equal(view.container.querySelector('[role="alert"]'), null);
  assert.doesNotMatch(view.container.textContent, /Loading|unavailable|Could not load/);
  assert.equal(button(view.container, "Retry"), undefined);
  assert.equal(button(view.container, "New task").disabled, true, "nothing can be created before the list has loaded");

  fail = false;
  for (let i = 0; i < 40 && !/Daily brief/.test(view.container.textContent); i += 1) {
    await view.act(() => new Promise((resolve) => setTimeout(resolve, 50)));
  }
  assert.equal(view.container.querySelector('[role="alert"]'), null);
  assert.match(view.container.textContent, /Daily brief/);
  assert.equal(button(view.container, "New task").disabled, false);
  await view.unmount();
});

test("a refused memory read is asked once, not again and again", async () => {
  const calls = stubFetch([
    ["/api/scheduler/tasks", () => json(200, [])],
    ["/api/memory/refs", () => json(400, { error: "bad topic" })],
  ]);
  const view = await render(h(SchedulerPage));
  await view.act(settle);
  await view.act(() => button(view.container, "Use Daily brief").click());
  // A read that failed for the moment is repeated after 0.5 s.
  await view.act(() => new Promise((resolve) => setTimeout(resolve, 700)));
  assert.equal(calls.filter(([url]) => url.startsWith("/api/memory/refs")).length, 1);
  await view.unmount();
});

test("memory is read when the form opens, and saving before it arrives keeps the task's reference", async () => {
  let answerRefs;
  const task = { id: "1", title: "Daily brief", type: "recurring", enabled: true, prompt: "p", cron: "0 8 * * 1-5", memory_refs: [{ workspace_id: "w-1", memory_id: "mem-a" }] };
  let sent;
  const calls = stubFetch([
    ["/api/scheduler/tasks/1", (_url, init) => { sent = JSON.parse(init.body); return json(200, { ...task, ...sent }); }],
    ["/api/scheduler/tasks", () => json(200, [task])],
    ["/api/memory/refs", () => new Promise((resolve) => { answerRefs = resolve; })],
  ]);
  const refReads = () => calls.filter(([url]) => url.startsWith("/api/memory/refs")).length;
  const view = await render(h(SchedulerPage));
  await prefetchScheduler();
  await view.act(settle);
  assert.equal(refReads(), 0, "neither the prefetch nor the page reads memory");
  await view.act(() => [...view.container.querySelectorAll("button")].find((el) => el.textContent.includes("Daily brief")).click());
  await view.act(() => button(view.container, "Edit").click());
  assert.equal(refReads(), 1);
  const memory = () => view.container.querySelector('select[aria-label="Memory context"]');
  assert.equal(memory().value, "mem-a");
  await view.act(async () => { button(view.container, "Save").click(); await settle(); });
  assert.deepEqual(sent.memory_refs, [{ workspace_id: "w-1", memory_id: "mem-a" }]);

  await view.act(async () => { answerRefs(json(200, [{ workspace_id: "w-1", memory_id: "mem-a", topic_path: "a.md", content: "Fact" }])); await settle(); });
  await view.unmount();
});

test("a second visit draws the kept list before any read answers", async () => {
  stubFetch([
    ["/api/scheduler/tasks", () => json(200, [{ id: "1", title: "Daily brief", type: "recurring", enabled: true, prompt: "p", cron: "0 8 * * 1-5", memory_refs: [] }])],
    ["/api/memory/refs", () => json(200, [])],
  ]);
  const first = await render(h(SchedulerPage));
  await first.act(settle);
  await first.unmount();
  const held = [];
  globalThis.fetch = () => new Promise((resolve) => held.push(() => resolve(json(200, []))));
  const second = await render(h(SchedulerPage));
  assert.match(second.container.textContent, /Daily brief/);
  // Answer the held reads so the next test does not join them.
  await second.act(async () => { held.forEach((answer) => answer()); await settle(); });
  await second.unmount();
});

test("an empty list offers suggestions whose Use prefills the create form", async () => {
  stubFetch([
    ["/api/scheduler/tasks", () => json(200, [])],
    ["/api/memory/refs", () => json(200, [])],
  ]);
  const view = await render(h(SchedulerPage));
  await view.act(settle);
  const uses = [...view.container.querySelectorAll("button")].filter((el) => /^Use /.test(el.getAttribute("aria-label") ?? ""));
  assert.deepEqual(uses.map((el) => el.getAttribute("aria-label")), ["Use Daily brief", "Use Weekly review", "Use Follow-up monitor", "Use Sort new files"]);

  await view.act(() => uses[2].click());
  assert.match(view.container.textContent, /Create scheduled task/);
  const type = view.container.querySelector('select[aria-label="Type"]');
  assert.deepEqual([...type.querySelectorAll("option")].map((o) => o.value), ["once", "recurring", "event", "monitor"], "the form creates every kind but webhooks");
  assert.equal(type.value, "monitor");
  const inputs = [...view.container.querySelectorAll("input")].map((el) => el.value);
  assert.ok(inputs.includes("Follow-up monitor"));
  assert.ok(inputs.includes("0 9 * * 1-5"));
  await view.unmount();
});

test("a failed create keeps the form open and shows the server's message", async () => {
  stubFetch([
    ["/api/scheduler/tasks", (_url, init) => (init.method === "POST" ? json(400, { error: { message: "cron is invalid" } }) : json(200, []))],
    ["/api/memory/refs", () => json(200, [])],
  ]);
  const view = await render(h(SchedulerPage));
  await view.act(settle);
  await view.act(() => button(view.container, "Use Daily brief").click());
  await view.act(async () => { button(view.container, "Create").click(); await settle(); });
  assert.equal(view.container.querySelector('[role="alert"]')?.textContent, "cron is invalid");
  assert.match(view.container.textContent, /Create scheduled task/);
  await view.unmount();
});

test("row actions carry the task's name and a pause PATCHes enabled", async () => {
  const calls = stubFetch([
    ["/api/scheduler/tasks/1", (_url, init) => json(200, { id: "1", title: "Daily brief", type: "recurring", enabled: JSON.parse(init.body).enabled, cron: "0 8 * * 1-5", memory_refs: [] })],
    ["/api/scheduler/tasks", () => json(200, [{ id: "1", title: "Daily brief", type: "recurring", enabled: true, prompt: "p", cron: "0 8 * * 1-5", memory_refs: [] }])],
    ["/api/memory/refs", () => json(200, [])],
  ]);
  const view = await render(h(SchedulerPage));
  await view.act(settle);
  assert.ok(button(view.container, "Delete Daily brief"));
  await view.act(async () => { button(view.container, "Pause Daily brief").click(); await settle(); });
  assert.deepEqual(calls.at(-1), ["/api/scheduler/tasks/1", "PATCH"]);
  assert.ok(button(view.container, "Resume Daily brief"), "the row flips to Resume once paused");
  await view.unmount();
});

test("Run now starts a task from its row and says what came of it", async () => {
  let refuse = false;
  const calls = stubFetch([
    ["/api/scheduler/tasks/1/run", () => refuse
      ? json(400, { error: { message: "The previous run has not finished." } }) : json(200, { started_now: 1 })],
    ["/api/scheduler/tasks", () => json(200, [{ id: "1", title: "Daily brief", type: "recurring", enabled: false, prompt: "p", cron: "0 8 * * 1-5", memory_refs: [] }])],
    ["/api/memory/refs", () => json(200, [])],
  ]);
  const view = await render(h(SchedulerPage));
  await view.act(settle);
  await view.act(async () => { button(view.container, "Run now Daily brief").click(); await settle(); });
  assert.deepEqual(calls.at(-1), ["/api/scheduler/tasks/1/run", "POST"]);
  assert.match(view.container.querySelector('[role="status"]').textContent, /“Daily brief” is running/);
  refuse = true;
  await view.act(async () => { button(view.container, "Run now Daily brief").click(); await settle(); });
  assert.match(view.container.querySelector('[role="alert"]').textContent, /previous run has not finished/);
  await view.unmount();
});

test("a one-time task that has fired shows how it ended, is not counted as active and cannot be paused", async () => {
  const once = { type: "once", enabled: true, run_at: "2026-11-07T15:30:00+08:00", memory_refs: [] };
  stubFetch([
    ["/api/scheduler/tasks", () => json(200, [
      { ...once, id: "1", title: "Broken", prompt: "p", once_result: { status: "failed" } },
      { ...once, id: "2", title: "Reminded", reminder: "r", once_result: { status: null } },
      { ...once, id: "3", title: "Waiting", prompt: "p", run_at: "2099-01-01T00:00:00Z" },
    ])],
    ["/api/memory/refs", () => json(200, [])],
  ]);
  const view = await render(h(SchedulerPage));
  await view.act(settle);
  const row = (title) => [...view.container.querySelectorAll("button")].find((el) => el.textContent.includes(title)).textContent;
  assert.match(row("Broken"), /Failed/);
  assert.match(row("Reminded"), /Ran/);
  assert.match(row("Waiting"), /Active/);
  assert.match(view.container.textContent, /1 of 3 active/);
  assert.equal(button(view.container, "Pause Broken"), undefined);
  assert.equal(button(view.container, "Pause Reminded"), undefined);
  assert.ok(button(view.container, "Pause Waiting"));
  await view.unmount();
});

test("the List and Calendar switch sits at the end of the type row, and the tab count follows the list", async () => {
  stubFetch([
    ["/api/scheduler/tasks", () => json(200, [])],
    ["/api/memory/refs", () => json(200, [])],
  ]);
  const counts = [];
  const view = await render(h(ScheduledTasks, { header, onCountChange: (n) => counts.push(n) }));
  await view.act(settle);
  const switcher = view.container.querySelector('[aria-label="Scheduled tasks view"]');
  const types = view.container.querySelector('[role="tablist"][aria-label="Task types"]');
  assert.ok(switcher && types && types.parentElement.contains(switcher), "the switch shares the type row");
  await view.act(() => button(view.container, "Calendar").click());
  assert.match(view.container.textContent, /No tasks yet\. Click a day/);
  assert.equal(counts.at(-1), 0);
  await view.unmount();
});
