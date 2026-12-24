// Tasks that start when something happens: the form tests and creates one, the task's window
// shows why something started or did not, and an account's secret is only ever sent.
import assert from "node:assert/strict";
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
    "/components/ui/dialog.tsx": "export const Dialog = ({ open, children }) => (open ? children : null); export const DialogContent = ({ children }) => children; export const DialogHeader = DialogContent; export const DialogTitle = DialogContent; export const DialogDescription = DialogContent; export const DialogFooter = DialogContent;",
    "/components/ui/select.tsx": [
      "import { createElement as h } from 'react';",
      "export const SimpleSelect = ({ label, value, options, onValueChange, ...rest }) => h('select', { 'aria-label': label ?? rest['aria-label'], value, onChange: (e) => onValueChange(e.target.value) }, options.map((o) => h('option', { key: o.value, value: o.value }, o.label)));",
    ].join("\n"),
  },
});
installDom();
globalThis.getComputedStyle = () => ({ getPropertyValue: () => "", display: "block" });

const { createElement: h } = await import("react");
const { ScheduledTasks } = await import("../../components/scheduler/scheduler-page.tsx");
const { ManagePageHeader } = await import("../../components/ui/manage-page.tsx");
const { forgetKept } = await import("../../lib/abilities/kept-read.ts");
const model = await import("../../components/scheduler/event-task-model.ts");
const { formFromTask, taskOccurrences, taskPayload } = await import("../../components/scheduler/scheduler-view-model.mjs");
const header = (parts) => h(ManagePageHeader, { title: "Tasks", ...parts });
const page = () => h(ScheduledTasks, { header });
const en = (text) => text;

const SOURCES = {
  accounts: [], channels: [], services: { mail: [], calendar: [], service: [] },
  mail_providers: { "gmail.com": { host: "imap.gmail.com", port: 993, password: true, help: "https://example.com/help" }, "outlook.com": { host: "o", port: 993, password: false, help: "" } },
  default_cron: { mail: "*/5 * * * *", chat: null, calendar: "* * * * *", folder: "* * * * *", page: "*/30 * * * *", repository: "*/5 * * * *", service: "*/10 * * * *" },
  most_runs: 12, repository_events: ["issue", "push"],
};
const STATE = { checked_at: 1767600000, error: null, next_check: 1767600300, waiting: 1, held_until: null, runs_last_hour: 2, most_runs: 12 };
const TASK = { id: "t1", title: "Bills", type: "event", enabled: true, prompt: "File it.", cron: "* * * * *", memory_refs: [], event: { kind: "folder", path: "/in", pattern: "*.pdf" }, event_state: { ...STATE, activity: null } };

function serve(routes) {
  const calls = [];
  globalThis.fetch = async (url, init = {}) => {
    calls.push([init.method ?? "GET", url, init.body ? JSON.parse(init.body) : undefined]);
    const found = routes.find(([method, prefix]) => method === (init.method ?? "GET") && url.startsWith(prefix));
    const [status, body] = found ? found[2](url, init) : [404, {}];
    return { ok: status < 300, status, json: async () => body };
  };
  return calls;
}
function setValue(element, value) {
  if (element.tagName === "INPUT") element.type ||= "text"; // the document has no default type, and React only follows typed inputs
  if (element.tagName === "SELECT") Object.defineProperty(element, "value", { configurable: true, value }); // the document has no selection
  else Object.getOwnPropertyDescriptor(Object.getPrototypeOf(element), "value").set.call(element, value);
  element.dispatchEvent(new Event(element.tagName === "SELECT" ? "change" : "input", { bubbles: true }));
}
const settle = () => new Promise((resolve) => setTimeout(resolve, 0));
const button = (name) => [...document.querySelectorAll("button")].find((el) => el.getAttribute("aria-label") === name || el.textContent.trim() === name);
const select = (name) => document.querySelector(`select[aria-label="${name}"]`);
const field = (name) => [...document.querySelectorAll("label")].find((el) => el.textContent.startsWith(name))?.querySelector("input, textarea");

afterEach(() => { document.body.innerHTML = ""; forgetKept(); });

test("an event task is tested and created from the form", async () => {
  const calls = serve([
    ["POST", "/api/scheduler/event-sources/try", () => [200, { items: [{ title: "bill.pdf", text: "", at: 1 }], passed_over: [{ title: "note.txt", en: "the name does not fit *.pdf", zh: "" }], note: ["", ""], error: null }]],
    ["GET", "/api/scheduler/event-sources", () => [200, SOURCES]],
    ["GET", "/api/scheduler/tasks", () => [200, []]],
    ["GET", "/api/memory/refs", () => [200, []]],
    ["POST", "/api/scheduler/tasks", (_url, init) => [201, { ...TASK, ...JSON.parse(init.body) }]],
  ]);
  const view = await render(page());
  await view.act(settle);
  await view.act(async () => { button("New task").click(); });
  await view.act(async () => { setValue(select("Type"), "event"); await settle(); });
  assert.equal(button("Create").disabled, true, "a mailbox is still missing");
  assert.ok(button("Add mailbox…"));
  await view.act(async () => { setValue(select("What happens"), "folder"); });
  assert.equal(button("Test").disabled, true);
  await view.act(async () => { setValue(field("Folder"), "/in"); });
  await view.act(async () => { setValue(field("File names"), "*.pdf"); });
  assert.match(document.body.textContent, /other tasks waiting for events save here start nothing/);
  await view.act(async () => { button("Also files that recurring, one-time and webhook tasks save").click(); });
  await view.act(async () => { button("Test").click(); await settle(); });
  assert.match(document.body.textContent, /Fits bill\.pdf/);
  assert.match(document.body.textContent, /note\.txt — the name does not fit/);
  assert.match(document.body.textContent, /Write what the agent should do\./);
  await view.act(async () => { setValue(select("Then"), "reminder"); });
  assert.match(document.body.textContent, /Write what the notification says\./);
  await view.act(async () => { setValue(field("Notification"), "A bill came"); });
  await view.act(async () => { button("Create").click(); await settle(); });
  const [, , sent] = calls.find(([method, url]) => method === "POST" && url === "/api/scheduler/tasks");
  // Without a title it is named after what it waits for.
  assert.deepEqual(sent, { title: "New file in /in · *.pdf", type: "event", reminder: "A bill came", event: { kind: "folder", path: "/in", pattern: "*.pdf", task_files: true }, cron: "" });
  assert.match(document.body.textContent, /New file in \/in · \*\.pdf/);
});

test("the task's window lists what started it and why something did not, and checks on demand", async () => {
  const activity = [
    { at: 1767600000, what: "started", en: "", zh: "", count: 2, titles: ["a.pdf", "b.pdf"] },
    { at: 1767599000, what: "passed", en: "the name does not fit *.pdf", zh: "", count: 1, title: "note.txt" },
    { at: 1767598000, what: "failed", en: "The folder is not there.", zh: "", count: 3 },
  ];
  let answer = [200, { ...STATE, activity, started_now: 0, waiting: 0 }];
  serve([
    ["POST", "/api/scheduler/tasks/t1/check", () => answer],
    ["GET", "/api/scheduler/tasks/t1/events", () => [200, { ...STATE, activity }]],
    ["GET", "/api/scheduler/tasks", () => [200, [TASK]]],
  ]);
  const view = await render(page());
  await view.act(settle);
  assert.match(document.body.textContent, /1 waiting/);
  await view.act(async () => { [...document.querySelectorAll("button, [role=button]")].find((el) => el.textContent.includes("Bills")).click(); await settle(); });
  const text = document.body.textContent;
  for (const said of [/Started a run for 2 events/, /a\.pdf; b\.pdf/, /Started nothing/, /note\.txt — the name does not fit/, /Check failed \(3 times\)/, /2 of 12 runs this hour/]) assert.match(text, said);
  await view.act(async () => { button("Check now").click(); await settle(); });
  assert.match(document.body.textContent, /Nothing new\./);
  answer = [400, { error: { message: "The previous run has not finished.", message_zh: "x" } }];
  await view.act(async () => { button("Check now").click(); await settle(); });
  assert.match(document.querySelector("[role=alert]").textContent, /previous run/);
  await view.unmount?.();
});

test("an account is added with a hint for its provider, and one without passwords is sent to the MCP page", async () => {
  const calls = serve([
    ["GET", "/api/scheduler/event-sources", () => [200, SOURCES]],
    ["GET", "/api/scheduler/tasks", () => [200, [TASK]]],
    ["POST", "/api/scheduler/event-accounts", () => [201, { id: "a", kind: "mail", name: "me@gmail.com" }]],
  ]);
  const view = await render(page());
  await view.act(settle);
  await view.act(async () => { button("Accounts for event tasks").click(); await settle(); });
  assert.match(document.body.textContent, /No accounts yet/);
  await view.act(async () => { setValue(select("Add account"), "mail"); });
  await view.act(async () => { setValue(field("Mail address"), "me@outlook.com"); });
  assert.ok(button("Open the MCP page") && button("Check and add").disabled);
  await view.act(async () => { setValue(field("Mail address"), "me@own.example"); });
  assert.ok(field("IMAP server"), "the server of an unknown provider is asked for");
  await view.act(async () => { setValue(field("Mail address"), "me@gmail.com"); });
  assert.equal(document.querySelector("a[href='https://example.com/help']").textContent, "How to create one");
  const secret = field("App password");
  assert.equal(secret.type, "password");
  await view.act(async () => { setValue(secret, "abcd"); });
  await view.act(async () => { document.querySelector("#event-account-form").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })); await settle(); });
  const sent = calls.find(([method, url]) => method === "POST" && url === "/api/scheduler/event-accounts");
  assert.equal(sent[2].secret, "abcd");
});

test("a kept password is asked for again when the server of an account changes", async () => {
  const account = { id: "a", kind: "mail", name: "Work", user: "me@own.example", host: "imap.own.example", port: 993 };
  const calls = serve([
    ["GET", "/api/scheduler/event-sources", () => [200, { ...SOURCES, accounts: [account] }]],
    ["GET", "/api/scheduler/tasks", () => [200, [TASK]]],
    ["PATCH", "/api/scheduler/event-accounts/a", () => [200, account]],
  ]);
  const view = await render(page());
  await view.act(settle);
  await view.act(async () => { button("Accounts for event tasks").click(); await settle(); });
  await view.act(async () => { button("Change Work").click(); });
  assert.equal(button("Save").disabled, false);
  await view.act(async () => { setValue(field("IMAP server"), "imap.new.example"); });
  assert.equal(button("Save").disabled, true);
  assert.equal(field("App password").getAttribute("placeholder"), "Enter it for the new server");
  await view.act(async () => { setValue(field("App password"), "new"); });
  await view.act(async () => { document.querySelector("#event-account-form").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })); await settle(); });
  assert.equal(calls.find(([method]) => method === "PATCH")[2].host, "imap.new.example");
});

test("words, payload and calendar of an event task", () => {
  assert.equal(model.eventWords({ kind: "mail", from: "boss" }, en), "On new mail · boss");
  assert.equal(model.eventWords({ kind: "calendar", minutes_before: 0 }, (_en, zh) => zh), "日程开始时");
  assert.deepEqual(model.eventPayload({ kind: "chat", channel: "slack", from: "", events: [], all_day: false }), { kind: "chat", channel: "slack" });
  assert.deepEqual(taskOccurrences(TASK, new Date(0), new Date(1e13)), [], "its cron says when it looks, not when it runs");
  const edited = { ...formFromTask(TASK), title: "Bills 2" };
  assert.deepEqual(taskPayload(edited, undefined, TASK), { title: "Bills 2", event: TASK.event, cron: "* * * * *", prompt: "File it.", memory_refs: [] });
  const service = { name: "Gmail", title: "Gmail", tools: [{ name: "search", title: "", about: "", fits: true, arguments: { q: "x" } }] };
  assert.deepEqual(model.newEvent("mail", { ...SOURCES, services: { ...SOURCES.services, mail: [service] } }).service, { server: "Gmail", tool: "search", arguments: { q: "x" } });
});
