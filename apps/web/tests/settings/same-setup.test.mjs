// Settings > Devices, same setup: what differs is shown before anything is written, choices go along, and
// what waits, failed or can be undone is said.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";

import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  stubs: { "@/lib/i18n": STUBS.i18n },
  replace: {
    "/components/ui/dialog.tsx": `import { createElement as h } from 'react';
      const box = ({ children }) => h('div', null, children);
      export const Dialog = box, DialogContent = box, DialogDescription = box, DialogFooter = box, DialogHeader = box, DialogTitle = box;`,
    "/components/ui/confirm-dialog.tsx": "export const confirmAction = async (asked) => { globalThis.__asked.push(asked.title); return true; };",
    "/components/ui/checkbox.tsx": `import { createElement as h } from 'react';
      export const Checkbox = ({ checked, onCheckedChange }) => h('button', { 'data-checked': String(checked), onClick: () => onCheckedChange(!checked) });`,
    "/components/ui/switch.tsx": `import { createElement as h } from 'react';
      export const Switch = ({ checked, onCheckedChange, ...rest }) => h('button', { role: 'switch', 'aria-label': rest['aria-label'], onClick: () => onCheckedChange(!checked) }, String(checked));`,
    "/components/ui/select.tsx": `import { createElement as h } from 'react';
      export const SimpleSelect = ({ options, onValueChange, value, ...rest }) => h('span', { 'data-select': rest['aria-label'] },
        options.map((o) => h('button', { key: o.value, 'data-value': o.value, 'data-on': String(o.value === value), onClick: () => onValueChange(o.value) }, o.label)));`,
  },
});
installDom();
window.fetch = (...args) => globalThis.fetch(...args);
globalThis.__asked = [];
const { act, createElement: h } = await import("react");
const { SameSetupSection } = await import("../../components/settings/devices/same-setup-section.tsx");
const { notAskedWords } = await import("../../lib/own-computers/own-computers.ts");
const { noticeWords, reasonWords, said, standingWords, useOwnComputers } = await import("../../lib/own-computers/own-computers.ts");
const en = (english) => english;
const zh = (_english, chinese) => chinese;
const settle = () => act(() => new Promise((resolve) => setTimeout(resolve, 20)));

let view;
let sent;
const laptop = (over = {}) => ({ id: "laptop", name: "Laptop", enabled: true, on: false, kinds: ["settings", "commands"], last: null, waiting: 0, apart: 0, ...over });
const row = (over) => ({ here: "", there: "", on_here: true, on_there: true, secrets: [], ...over });

function answers(state, routes = {}) {
  sent = [];
  globalThis.fetch = async (url, init = {}) => {
    const path = String(url).replace("/api/own-computers", "");
    const key = `${init.method ?? "GET"} ${path}`;
    if (init.method) sent.push([key, init.body ? JSON.parse(init.body) : undefined]);
    const answer = key === "GET " ? { computers: [], runs: [], moves: [], gives_keys: false, ...state } : routes[key] ?? {};
    const { status = 200, ...body } = answer;
    return new Response(JSON.stringify(body), { status });
  };
}
const button = (label, root = view.container) => [...root.querySelectorAll("button")].find((b) => b.textContent === label);
const click = async (element) => { await view.act(async () => element.click()); await settle(); };

afterEach(async () => { await view?.unmount(); view = undefined; useOwnComputers.setState({ state: null, failure: "" }); });

test("without a paired computer there is nothing to see", async () => {
  answers({});
  view = await render(h(SameSetupSection));
  await settle();
  assert.equal(view.container.textContent, "");
});

test("a computer that is paired while the page is open appears", async () => {
  const { useMachines } = await import("../../lib/machines/store.ts");
  answers({});
  view = await render(h(SameSetupSection));
  await settle();
  answers({ computers: [laptop()] });
  await act(async () => useMachines.setState({ items: [{ id: "laptop", name: "Laptop", enabled: true, connection: { kind: "openprogram" }, kind: "openprogram" }] }));
  await settle();
  assert.match(view.container.textContent, /Laptop.*Not shared/);
  await act(async () => useMachines.setState({ items: [] }));
});

test("a computer nobody has said whose it is waits for that answer", async () => {
  answers({ computers: [], not_asked: [{ id: "laptop", name: "Laptop" }] });
  view = await render(h(SameSetupSection));
  await settle();
  assert.match(view.container.textContent, /Laptop.*Is it yours\? Answer the question above/);
  assert.equal(view.container.querySelectorAll("button").length, 0);
  assert.match(notAskedWords("Laptop", zh), /Laptop 是你的吗/);
  assert.match(noticeWords("not_mine_there", "Laptop", en), /not among your devices on Laptop/);
});

test("turning it on first shows what would change, and sends the choices", async () => {
  answers({ computers: [laptop()] }, {
    "POST /machines/laptop/compare": {
      name: "Laptop", kinds: ["settings", "commands"], same: 3, notices: ["keys_off"], other_side: false, rows: [
        row({ id: "commands/both.md", kind: "commands", label: "both.md", action: "choose" }),
        row({ id: "commands/plan.md", kind: "commands", label: "plan.md", action: "send", on_there: false }),
        row({ id: "commands/old.md", kind: "commands", label: "old.md", action: "fetch", on_there: false }),
        row({ id: "commands/key.md", kind: "commands", label: "key.md", action: "stay", reason: "key_inside", reason_text: "holds a key", reason_text_zh: "含有密钥" }),
      ],
    },
    "POST /machines/laptop/difference": { here: "mine", there: "yours" },
    "POST /machines/laptop/sync": { sent: 1, fetched: 2, refused: [], at: 1, worked_at: 1 },
  });
  view = await render(h(SameSetupSection));
  await settle();
  assert.match(view.container.textContent, /Laptop.*Not shared/);
  await click(view.container.querySelector('[role="switch"]'));
  const words = view.container.textContent;
  for (const said of [/does not give out its keys/, /both\.mdDifferent on both/, /plan\.mdGoes to Laptop/, /old\.mdRemoved here/,
    /key\.mdHolds a key/, /1 without a choice waits/]) assert.match(words, said);
  assert.equal(sent.filter(([key]) => key.endsWith("/sync")).length, 0, "nothing is written yet");
  await click(view.container.querySelector('[aria-label="Compare both.md"]'));
  assert.match(view.container.textContent, /This computermine.*Laptopyours/);
  const choose = (label, value) => click(view.container.querySelector(`[data-select="What becomes of ${label}"] [data-value="${value}"]`));
  await choose("both.md", "there");
  await choose("plan.md", "apart");
  await click(button("Turn on"));
  assert.deepEqual(sent.at(-1), ["POST /machines/laptop/sync",
    { kinds: ["settings", "commands"], choices: { "commands/both.md": "there", "commands/plan.md": "apart" }, on: true }]);
});

test("turning it off, undoing a run, and a move that broke off", async () => {
  answers({
    computers: [laptop({ on: true, waiting: 2, last: { at: 1, error: "offline", message: "Laptop cannot be reached.", message_zh: "无法连接 Laptop。" } })],
    runs: [{ id: "r1", machine_id: "laptop", name: "Laptop", at: 1, undone: false, sent: 2, fetched: 1, from_there: false, items: [{ label: "plan.md" }] }],
    moves: [{ id: "m1", session_id: "s", machine_id: "laptop", name: "Laptop", way: "there", title: "Trip", state: "interrupted", stage: "sending", done: 1, total: 2, at: 1 }],
  }, { "POST /runs/r1/undo": { undone: 3, kept: [] } });
  view = await render(h(SameSetupSection));
  await settle();
  assert.match(view.container.textContent, /2 items wait for your choice · Laptop cannot be reached/);
  assert.match(view.container.textContent, /Laptop: 2 sent, 1 received.*plan\.md/);
  assert.match(view.container.textContent, /Trip.*Interrupted/);
  await click(button("Undo"));
  assert.deepEqual(sent.at(-1), ["POST /runs/r1/undo", undefined]);
  assert.equal(globalThis.__asked.length, 1);
  await click(button("Try again"));
  assert.equal(sent.at(-1)[0], "POST /moves/m1/again");
  await click(view.container.querySelector('[role="switch"]'));
  assert.deepEqual(sent.at(-1), ["PATCH /machines/laptop", { on: false }]);
});

test("a reason and a refusal are the Worker's sentences in the reader's language", () => {
  const held = row({ reason: "program_missing", reason_text: "starts a program", reason_text_zh: "它启动的程序不存在", message: "/bin/x" });
  assert.equal(reasonWords(held, en), "Starts a program: /bin/x");
  assert.equal(reasonWords(held, zh), "它启动的程序不存在: /bin/x");
  assert.equal(reasonWords(row({ reason: "of_a_newer_version", reason_text: "", reason_text_zh: "" }), zh), "of_a_newer_version");
  assert.match(noticeWords("unreadable_there:mcp", "Laptop", en), /MCP servers: the file on Laptop is damaged/);
  const off = { message: "Laptop cannot be reached.", message_zh: "无法连接 Laptop。" };
  assert.deepEqual([said(off, en), said(off, zh)], ["Laptop cannot be reached.", "无法连接 Laptop。"]);
  assert.equal(said({ message: "OSError: x", message_zh: "" }, zh), "OSError: x");
  assert.match(standingWords(laptop({ last: { at: 1 } }), en), /Off\. What was shared stays/);
});
