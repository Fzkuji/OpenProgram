// Domain 03 scheduler regressions: TASK-01 (detail dialog width & Delete alignment),
// TASK-02 (paused vs webhook calendar notices), TASK-13 (shared Textarea),
// TASK-15 (monitor watch command view/edit/payload), TASK-17 (calendar polish),
// and TASK-21 (unified header search + delayed cold-load skeleton).
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { afterEach, test } from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  stubs: {
    "next/dynamic": "export default () => () => null;",
    "next/link": "import { createElement } from 'react'; export default ({ href, children, prefetch, ...props }) => createElement('a', { href, ...props }, children);",
    "@/lib/i18n": STUBS.i18n,
  },
  replace: {
    "/components/ui/dialog.tsx": [
      "import { createElement as h } from 'react';",
      "export const Dialog = ({ open, children }) => (open ? children : null);",
      "export const DialogContent = ({ className, children }) => h('div', { 'data-slot': 'dialog-content', className }, children);",
      "export const DialogHeader = ({ children }) => h('div', null, children);",
      "export const DialogTitle = ({ children }) => h('h2', null, children);",
      "export const DialogDescription = ({ children }) => h('p', null, children);",
      "export const DialogFooter = ({ className, children }) => h('div', { 'data-slot': 'dialog-footer', className }, children);",
    ].join("\n"),
    "/components/ui/confirm-dialog.tsx": [
      "export const confirmAction = async (opts) => {",
      "  (globalThis.__confirmCalls ??= []).push(opts);",
      "  return globalThis.__confirmResult ?? true;",
      "};",
    ].join("\n"),
    "/components/ui/select.tsx": [
      "import { createElement as h } from 'react';",
      "export const SimpleSelect = ({ label, value, options, onValueChange, className }) => h('select', { 'aria-label': label, value, className, onChange: (e) => onValueChange(e.target.value) }, options.map((o) => h('option', { key: o.value, value: o.value }, o.label)));",
    ].join("\n"),
  },
});
installDom();

const { createElement: h } = await import("react");
const { ScheduledTasks } = await import("../../components/scheduler/scheduler-page.tsx");
const { ManagePageHeader } = await import("../../components/ui/manage-page.tsx");
const { forgetKept } = await import("../../lib/abilities/kept-read.ts");
const {
  calendarHiddenCounts,
  calendarPausedCount,
  calendarTaskCount,
  calendarWebhookCount,
  filterTasks,
  formFromTask,
  taskPayload,
} = await import("../../components/scheduler/scheduler-view-model.mjs");

const read = (path) => readFileSync(new URL(`../../${path}`, import.meta.url), "utf8");
const header = (parts) => h(ManagePageHeader, { title: "Tasks", ...parts });
const json = (status, body) => ({ ok: status >= 200 && status < 300, status, json: async () => body });
const settle = () => new Promise((resolve) => setTimeout(resolve, 0));
const button = (container, name) =>
  [...container.querySelectorAll("button")].find((el) => el.getAttribute("aria-label") === name || el.textContent.trim() === name);

function stubFetch(routes) {
  const calls = [];
  globalThis.fetch = async (url, init = {}) => {
    calls.push([url, init.method ?? "GET", init.body ? JSON.parse(init.body) : null]);
    for (const [prefix, answer] of routes) if (url.startsWith(prefix)) return answer(url, init);
    return json(404, {});
  };
  return calls;
}

afterEach(() => {
  document.body.innerHTML = "";
  window.localStorage.clear();
  forgetKept();
});

test("TASK-02: calendar counts separate webhooks from paused scheduled tasks", () => {
  const sample = [
    { id: "1", type: "recurring", enabled: true },
    { id: "2", type: "recurring", enabled: false },
    { id: "3", type: "monitor", enabled: false },
    { id: "4", type: "once", enabled: false },
    { id: "5", type: "webhook", enabled: true },
    { id: "6", type: "webhook", enabled: false },
  ];
  assert.equal(calendarTaskCount(sample), 1);
  assert.equal(calendarWebhookCount(sample), 2);
  assert.equal(calendarPausedCount(sample), 3);
  assert.deepEqual(calendarHiddenCounts(sample), { webhookCount: 2, pausedCount: 3 });
  assert.equal(calendarTaskCount(sample) + calendarWebhookCount(sample) + calendarPausedCount(sample), sample.length);
});

test("TASK-02: calendar UI never reports paused tasks as webhook tasks", async () => {
  window.localStorage.setItem("openprogram.scheduler.view", "calendar");
  stubFetch([
    ["/api/scheduler/tasks", () => json(200, [
      { id: "1", title: "Daily brief", type: "recurring", enabled: true, prompt: "p", cron: "0 8 * * *", memory_refs: [] },
      { id: "2", title: "Paused 1", type: "recurring", enabled: false, prompt: "p", cron: "0 9 * * *", memory_refs: [] },
      { id: "3", title: "Paused 2", type: "monitor", enabled: false, prompt: "p", cron: "0 */6 * * *", watch: "check", memory_refs: [] },
    ])],
    ["/api/memory/refs", () => json(200, [])],
  ]);
  const view = await render(h(ScheduledTasks, { header }));
  await view.act(settle);
  const notes = [...view.container.querySelectorAll('[role="status"]')].map((el) => el.textContent);
  assert.ok(notes.some((line) => /2 paused tasks are hidden from the calendar until you resume them\./.test(line)));
  assert.ok(notes.every((line) => !/webhook/i.test(line)), "paused tasks must never be labeled as webhook tasks");
  await view.unmount();
});

test("TASK-15: watch command round-trips through formFromTask, filterTasks, taskPayload, detail and edit dialogs", async () => {
  const monitor = {
    id: "m1",
    title: "Docs site link check",
    type: "monitor",
    enabled: true,
    cron: "0 */6 * * *",
    watch: "python -m scripts.docs_site.checklinks",
    prompt: "Report broken links",
    memory_refs: [],
  };
  assert.equal(filterTasks([monitor], "monitor", "checklinks").length, 1);

  const editForm = formFromTask(monitor);
  assert.equal(editForm.watch, "python -m scripts.docs_site.checklinks");
  const patchPayload = taskPayload({ ...editForm, watch: "python -m scripts.docs_site.check --all" }, undefined, monitor);
  assert.equal(patchPayload.watch, "python -m scripts.docs_site.check --all");
  const createPayload = taskPayload({ title: "New monitor", type: "monitor", prompt: "Alert", runAt: "", cron: "0 * * * *", memoryId: "", watch: "git status" }, undefined, null);
  assert.equal(createPayload.watch, "git status");

  const calls = stubFetch([
    ["/api/scheduler/tasks/m1", (_url, init) => json(200, { ...monitor, ...JSON.parse(init.body) })],
    ["/api/scheduler/tasks", () => json(200, [monitor])],
    ["/api/memory/refs", () => json(200, [])],
  ]);
  const view = await render(h(ScheduledTasks, { header }));
  await view.act(settle);

  // Open Detail dialog -> verifies TASK-01 width/footer + TASK-15 monospaced Watch command
  const rowBtn = [...view.container.querySelectorAll("button")].find((el) => el.textContent.includes("Docs site link check"));
  await view.act(() => rowBtn.click());
  const dialog = view.container.querySelector('[data-slot="dialog-content"]');
  assert.match(dialog.className, /sm:max-w-\[480px\]/, "TASK-01 detail dialog widens beyond sm:max-w-sm");
  const deleteBtn = button(dialog, "Delete");
  assert.match(deleteBtn.className, /sm:mr-auto/, "TASK-01 Delete separates left in footer");
  assert.match(dialog.textContent, /Watch command/);
  assert.match(dialog.textContent, /python -m scripts\.docs_site\.checklinks/);
  const watchDd = [...dialog.querySelectorAll("dd")].find((el) => el.textContent.includes("checklinks"));
  assert.match(watchDd.className, /font-mono/);

  // Open Edit dialog -> verifies Watch command input and shared Textarea (TASK-13)
  await view.act(() => button(dialog, "Edit").click());
  const editDialog = view.container.querySelector('[data-slot="dialog-content"]');
  const watchInput = [...editDialog.querySelectorAll("input")].find((el) => el.value === "python -m scripts.docs_site.checklinks");
  assert.ok(watchInput, "Edit dialog shows Watch command input");
  assert.match(watchInput.className, /font-mono/);
  assert.ok(editDialog.querySelector('[data-slot="textarea"]'), "TASK-13 uses shared Textarea primitive");
  await view.act(async () => { button(editDialog, "Save").click(); await settle(); });
  const patchCall = calls.find(([url, method]) => url === "/api/scheduler/tasks/m1" && method === "PATCH");
  assert.equal(patchCall[2].watch, "python -m scripts.docs_site.checklinks");
  await view.unmount();
});

test("TASK-13 / TASK-17 / TASK-21: scheduler styles remove hand-rolled textarea, unify 760px padding and polish calendar", () => {
  const pageCss = read("components/scheduler/scheduler-page.module.css");
  assert.doesNotMatch(pageCss, /\.form textarea/, "TASK-13 removes custom .form textarea CSS");
  assert.doesNotMatch(pageCss, /\.headerSearch\s*\{/, "TASK-21 uses shared MANAGE_HEADER_SEARCH");
  assert.match(pageCss, /@media \(max-width: 760px\)\s*\{[\s\S]*?\.content\s*\{[\s\S]*?padding:\s*14px 16px 16px;/);

  const calCss = read("components/scheduler/scheduler-calendar.module.css");
  assert.match(calCss, /\.is-dark \.sx__date-input-label/);
  assert.match(calCss, /\.is-dark \.sx__view-selection-label/);
  assert.match(calCss, /\.op-scheduler-run[\s\S]*?text-overflow:\s*ellipsis/);

  const calSrc = read("components/scheduler/scheduler-calendar.tsx");
  assert.match(calSrc, /DEFAULT_SCROLL_HOUR\s*=\s*8/);
  assert.match(calSrc, /\.sx__week-grid/);
});

test("PROD-07: calendarPausedCount excludes fired one-time tasks, Webhooks filter works, reminder/command edit round-trips, and detail footer uses 2-col mobile grid", async () => {
  // Fired one-time tasks (ran / failed / missed) have enabled: false on the wire
  // but cannot be resumed and must NOT inflate calendarPausedCount.
  const mixed = [
    { id: "a", type: "recurring", enabled: true },
    { id: "b", type: "recurring", enabled: false },
    { id: "c", type: "once", enabled: false, once_result: { status: "ran" } },
    { id: "d", type: "once", enabled: false, once_result: { status: "failed" } },
    { id: "e", type: "once", enabled: false, once_result: { status: "missed" } },
    { id: "f", type: "once", enabled: false },
    { id: "g", type: "webhook", enabled: true },
  ];
  assert.equal(calendarPausedCount(mixed), 2, "only resumable paused tasks are counted");
  assert.equal(calendarWebhookCount(mixed), 1);

  // Reminder and command round-trip through formFromTask & taskPayload.
  const reminderTask = {
    id: "r1",
    title: "Stretch reminder",
    type: "once",
    enabled: false,
    run_at: new Date(2026, 10, 12, 10, 0).toISOString(),
    reminder: "Stand up and stretch",
    once_result: { status: "ran" },
    memory_refs: [],
  };
  const commandTask = {
    id: "c1",
    title: "Nightly backup",
    type: "recurring",
    enabled: true,
    cron: "0 2 * * *",
    command: "tar -czf backup.tgz /data",
    memory_refs: [],
  };
  const webhookTask = {
    id: "w1",
    title: "Deploy hook",
    type: "webhook",
    enabled: true,
    prompt: "Check release",
    memory_refs: [],
  };
  const remForm = formFromTask(reminderTask);
  assert.equal(remForm.reminder, "Stand up and stretch");
  assert.equal(taskPayload({ ...remForm, reminder: "Hydrate" }, undefined, reminderTask).reminder, "Hydrate");
  const cmdForm = formFromTask(commandTask);
  assert.equal(cmdForm.command, "tar -czf backup.tgz /data");
  assert.equal(taskPayload({ ...cmdForm, command: "rsync -a /data /bak" }, undefined, commandTask).command, "rsync -a /data /bak");

  (globalThis.__confirmCalls ??= []).length = 0;
  globalThis.__confirmResult = true;
  const calls = stubFetch([
    ["/api/scheduler/tasks/r1", (_url, init) => json(200, { ...reminderTask, ...JSON.parse(init.body) })],
    ["/api/scheduler/tasks/c1", (_url, init) => init.method === "DELETE" ? json(200, {}) : json(200, { ...commandTask, ...JSON.parse(init.body) })],
    ["/api/scheduler/tasks", () => json(200, [reminderTask, commandTask, webhookTask])],
    ["/api/memory/refs", () => json(200, [])],
  ]);

  const view = await render(h(ScheduledTasks, { header }));
  await view.act(settle);

  // Webhooks filter tab appears when webhooks exist and filters down to webhook tasks.
  const webhookTab = [...view.container.querySelectorAll('[role="tab"]')].find((el) => el.textContent.includes("Webhooks"));
  assert.ok(webhookTab, "Webhooks filter tab is rendered");
  await view.act(() => webhookTab.click());
  assert.ok(view.container.textContent.includes("Deploy hook"));
  assert.ok(!view.container.textContent.includes("Nightly backup"));
  const allTab = [...view.container.querySelectorAll('[role="tab"]')].find((el) => el.textContent.includes("All tasks"));
  await view.act(() => allTab.click());

  // Open Reminder task -> Detail footer uses 2-col mobile grid, Edit dialog exposes Reminder textarea & PATCHes it.
  const remRow = [...view.container.querySelectorAll("button")].find((el) => el.textContent.includes("Stretch reminder"));
  await view.act(() => remRow.click());
  const detailFooter = view.container.querySelector('[data-slot="dialog-footer"]');
  assert.match(detailFooter.className, /grid-cols-2/);
  assert.match(detailFooter.className, /sm:flex/);

  await view.act(() => button(view.container, "Edit").click());
  const editDialog = view.container.querySelector('[data-slot="dialog-content"]');
  assert.match(editDialog.textContent, /Update the schedule to run it again/, "fired once task avoids misleading 'next run' copy");
  const remTextarea = [...editDialog.querySelectorAll("textarea")].find((el) => el.value === "Stand up and stretch");
  assert.ok(remTextarea, "Edit dialog exposes reminder textarea");
  await view.act(async () => { button(editDialog, "Save").click(); await settle(); });
  const patchRem = calls.find(([url, method]) => url === "/api/scheduler/tasks/r1" && method === "PATCH");
  assert.equal(patchRem?.[2]?.reminder, "Stand up and stretch");

  // Open Command task -> Edit exposes Command textarea; Delete delegates to shared confirmAction.
  const cmdRow = [...view.container.querySelectorAll("button")].find((el) => el.textContent.includes("Nightly backup"));
  await view.act(() => cmdRow.click());
  await view.act(() => button(view.container, "Edit").click());
  const cmdEditDialog = view.container.querySelector('[data-slot="dialog-content"]');
  const cmdTextarea = [...cmdEditDialog.querySelectorAll("textarea")].find((el) => el.value === "tar -czf backup.tgz /data");
  assert.ok(cmdTextarea, "Edit dialog exposes command textarea");
  await view.act(() => button(cmdEditDialog, "Cancel").click());

  await view.act(() => cmdRow.click());
  await view.act(async () => { button(view.container, "Delete").click(); await settle(); });
  assert.equal(globalThis.__confirmCalls.length, 1, "Delete uses shared confirmAction()");
  assert.equal(globalThis.__confirmCalls[0].destructive, true);
  assert.ok(calls.some(([url, method]) => url === "/api/scheduler/tasks/c1" && method === "DELETE"));
  await view.unmount();
});
