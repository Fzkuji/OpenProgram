// "Continue on another computer": the plan before the move, the choice of the project's place, how far it is,
// and the banner of the conversation that was left.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";

import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/lib/tabs/navigation/open-session": "export const openSession = (id) => globalThis.__opened.push(id);",
    "@/lib/nav/navigate": "export const navigate = (path) => globalThis.__opened.push(path);",
  },
  replace: {
    "/components/ui/dialog.tsx": `import { createElement as h } from 'react';
      const box = ({ children }) => h('div', null, children);
      export const Dialog = box, DialogContent = box, DialogDescription = box, DialogFooter = box, DialogHeader = box, DialogTitle = box;`,
    "/components/ui/checkbox.tsx": `import { createElement as h } from 'react';
      export const Checkbox = ({ checked, onCheckedChange }) => h('button', { role: 'checkbox', 'aria-checked': String(checked), onClick: () => onCheckedChange(!checked) });`,
    "/components/ui/radio-group.tsx": `import { createElement as h, createContext, useContext } from 'react';
      const Pick = createContext(null);
      export const RadioGroup = ({ onValueChange, value, children }) => h(Pick.Provider, { value: { onValueChange, value } }, children);
      export const RadioGroupItem = ({ value }) => { const at = useContext(Pick); return h('button', { 'data-radio': value, 'data-on': String(at.value === value), onClick: () => at.onValueChange(value) }); };`,
  },
});
installDom({ pathname: "/s/s1" });
window.fetch = (...args) => globalThis.fetch(...args);
globalThis.__opened = [];
const { act, createElement: h } = await import("react");
const { ContinueElsewhere } = await import("../../components/own-computers/continue-dialog.tsx");
const { ContinuedBanner } = await import("../../components/chat/messages/cards/continued-banner.tsx");
const { askToContinue, loadOwnComputers, useOwnComputers } = await import("../../lib/own-computers/own-computers.ts");
const { setConversationDetails } = await import("../../lib/chat/conversation-details.ts");
const { useSessionStore } = await import("../../lib/session-store/index.ts");
const settle = () => act(() => new Promise((resolve) => setTimeout(resolve, 20)));

let view;
let sent = [];
let state;
const laptop = { id: "laptop", name: "Laptop", enabled: true, on: false, kinds: [], last: null, waiting: 0, apart: 0 };
const move = (over = {}) => ({ id: "m1", session_id: "s1", machine_id: "laptop", name: "Laptop", way: "there", title: "Trip", state: "running", stage: "sending", done: 1, total: 4, at: 1, ...over });
const plan = (over = {}) => ({
  session_id: "s1", machine_id: "laptop", way: "there", title: "Trip", name: "Laptop", size: 1, refused: null,
  project: { kind: "git", project: "trip", branch: "main", changed: 1, untracked: 1 },
  choices: [{ how: "worktree", project_id: "p", name: "trip", path: "/work/trip", changes: 2 }, { how: "new", path: "/work/trip-2" }, { how: "none" }],
  notes: [{ code: "ignored", text: "Files that Git ignores stay: .env", text_zh: "Git 忽略的文件不会移动：.env" }], ...over,
});
function answers(routes) {
  sent = [];
  globalThis.fetch = async (url, init = {}) => {
    const key = `${init.method ?? "GET"} ${String(url).replace("/api/own-computers", "")}`;
    if (init.method) sent.push([key, init.body ? JSON.parse(init.body) : undefined]);
    const answer = key === "GET " ? state : typeof routes[key] === "function" ? routes[key]() : routes[key] ?? {};
    const { status = 200, ...body } = answer;
    return new Response(JSON.stringify(body), { status });
  };
}
const button = (label) => [...view.container.querySelectorAll("button")].find((b) => b.textContent === label);
const click = async (element) => { await view.act(async () => element.click()); await settle(); };

afterEach(async () => {
  await view?.unmount(); view = undefined; globalThis.__opened = [];
  useOwnComputers.setState({ state: null, failure: "", asked: null, followed: [] });
});

test("what goes along, where the project goes and what stays are said first; then the move is followed", async () => {
  state = { computers: [laptop], runs: [], moves: [], gives_keys: false };
  answers({ "POST /moves/plan": plan(), "POST /moves": () => { state = { ...state, moves: [move()] }; return move(); } });
  askToContinue("s1");
  view = await render(h(ContinueElsewhere));
  await settle();
  const words = view.container.textContent;
  for (const said of [/The copy here is archived/, /Project trip · main · 2 uncommitted files go along/, /2 uncommitted changes, which stay untouched/, /Git ignores stay: \.env/]) assert.match(words, said);
  assert.equal(sent.length, 1, "only the plan was asked for");
  await click(view.container.querySelector('[data-radio="new"]'));
  assert.equal(view.container.querySelector('input[type="text"]').value, "/work/trip-2");
  await click(button("Continue on Laptop"));
  assert.deepEqual(sent.at(-1), ["POST /moves", { session_id: "s1", machine_id: "laptop", way: "there", choice: { how: "new", path: "/work/trip-2" } }]);
  assert.match(view.container.textContent, /Transferring/);
  assert.equal(view.container.querySelector('[role="progressbar"]').getAttribute("aria-valuenow"), "25");
  state = { ...state, moves: [move({ state: "done", stage: "done", new_session_id: "s2", archived: true, project: { name: "trip", folder: "/work/trip-2", how: "new", branch: "main" } })] };
  await act(() => loadOwnComputers());
  assert.match(view.container.textContent, /The conversation is on Laptop\. The copy it came from is archived.*\/work\/trip-2 \(main\)/);
  await click(button("Open it"));
  assert.deepEqual(globalThis.__opened, ["s2"]);
});

test("a refusal, a computer that is off, and none at all", async () => {
  state = { computers: [laptop], runs: [], moves: [], gives_keys: false };
  answers({ "POST /moves/plan": plan({ refused: { code: "running", message: "It is working.", message_zh: "它正在工作。" } }) });
  askToContinue("s1");
  view = await render(h(ContinueElsewhere));
  await settle();
  assert.match(view.container.textContent, /It is working/);
  assert.equal(button("Continue on Laptop").disabled, true);
  await view.unmount();

  answers({ "POST /moves/plan": { status: 409, error: "Laptop cannot be reached.", code: "offline" } });
  view = await render(h(ContinueElsewhere));
  await settle();
  assert.match(view.container.textContent, /Laptop cannot be reached/);
  await click(button("Try again"));
  assert.equal(sent.length, 2);
  await view.unmount();

  state = { ...state, computers: [] };
  useOwnComputers.setState({ state: null });
  answers({});
  view = await render(h(ContinueElsewhere));
  await settle();
  assert.match(view.container.textContent, /No other computer of yours is paired/);
  await click(button("Open Devices"));
  assert.deepEqual(globalThis.__opened, ["/settings/machines"]);
});

test("files Git ignores go along only when they are ticked, and not with the conversation alone", async () => {
  state = { computers: [laptop], runs: [], moves: [], gives_keys: false };
  answers({ "POST /moves/plan": plan({ ignored_files: [{ path: ".env", size: 12 }, { path: "local.env", size: 2048 }] }), "POST /moves": move() });
  askToContinue("s1");
  view = await render(h(ContinueElsewhere));
  await settle();
  assert.match(view.container.textContent, /files that Git ignores.*may hold keys.*\.env12 B.*local\.env2 KB/);
  await click(view.container.querySelector('[role="checkbox"]'));
  await click(button("Continue on Laptop"));
  assert.deepEqual(sent.at(-1)[1].choice.ignored, [".env"]);
  await view.unmount();
  useOwnComputers.setState({ state: null });
  view = await render(h(ContinueElsewhere));
  await settle();
  await click(view.container.querySelector('[role="checkbox"]'));
  await click(view.container.querySelector('[data-radio="none"]'));
  assert.doesNotMatch(view.container.textContent, /may hold keys/);
  await click(button("Continue on Laptop"));
  assert.deepEqual(sent.at(-1)[1].choice, { how: "none" });
});

test("closed while it is on its way, a notice says how it ended; one from another window is shown, not planned", async () => {
  const said = [];
  const hear = (event) => said.push(event.detail);
  window.addEventListener("op:toast", hear);
  state = { computers: [laptop], runs: [], moves: [move()], gives_keys: false };
  answers({});
  askToContinue("s1");
  view = await render(h(ContinueElsewhere));
  await settle();
  assert.match(view.container.textContent, /Transferring/);
  assert.equal(sent.length, 0);
  await click(button("Close"));
  assert.equal(view.container.textContent, "");
  state = { ...state, moves: [move({ state: "done", stage: "done", new_session_id: "s2", archived: true })] };
  await act(() => loadOwnComputers());
  await act(() => loadOwnComputers());
  assert.deepEqual(said.map((each) => each.message), ["Trip is on Laptop"]);
  said[0].action.run();
  assert.deepEqual(globalThis.__opened, ["s2"]);
  window.removeEventListener("op:toast", hear);
});

test("a move that arrived although it failed cannot be chosen anew", async () => {
  state = { computers: [laptop], runs: [], moves: [], gives_keys: false };
  answers({ "POST /moves/plan": plan(), "POST /moves": () => { state = { ...state, moves: [move({ state: "failed", stage: "arriving", error: "no_answer" })] }; return move(); },
    "POST /moves/m1/cancel": () => { state = { ...state, moves: [move({ state: "failed", error: "arrived", new_session_id: "s2" })] }; return { status: 409, error: "The conversation is on the other computer already.", code: "arrived" }; } });
  askToContinue("s1");
  view = await render(h(ContinueElsewhere));
  await settle();
  await click(button("Continue on Laptop"));
  await click(button("Choose again"));
  assert.match(view.container.textContent, /on the other computer already/);
  assert.equal(button("Choose again"), undefined);
  assert.ok(button("Try again"));
  assert.equal(sent.filter(([key]) => key === "POST /moves/plan").length, 1);
});

test("the conversation that was left says where it went on, and can be used here after all", async () => {
  state = { computers: [laptop], runs: [], moves: [], gives_keys: false };
  answers({ "POST /stay": { session_id: "s1" } });
  useSessionStore.setState({ currentSessionId: "s1", conversations: {} });
  setConversationDetails("s1", { continued: { on: { computer: "Laptop", machine_id: "laptop", session_id: "s2" }, from: null } });
  view = await render(h(ContinuedBanner));
  assert.match(view.container.textContent, /Continued on Laptop/);
  await click(button("Open it there"));
  assert.deepEqual(globalThis.__opened, ["s2"]);
  await click(button("Bring back"));
  assert.deepEqual(useOwnComputers.getState().asked, { sessionId: "s2", machineId: "laptop" });
  await click(button("Use this copy"));
  assert.deepEqual(sent, [["POST /stay", { session_id: "s1" }]]);
  assert.equal(view.container.textContent, "");
});

test("the menu row is there once a computer is paired, says the direction, and not for a private chat", async () => {
  const { useContinueElsewhere } = await import("../../lib/own-computers/use-continue-elsewhere.ts");
  const { useMachines } = await import("../../lib/machines/store.ts");
  const Row = (props) => h("p", null, useContinueElsewhere("s1", props.conv)?.label ?? "none");
  const label = async (conv) => {
    await view?.unmount();
    view = await render(h(Row, { conv }));
    return view.container.textContent;
  };
  useMachines.setState({ items: [] });
  assert.equal(await label({}), "none");
  useMachines.setState({ items: [{ id: "laptop", name: "Laptop", enabled: true, connection: { kind: "openprogram" }, kind: "openprogram" }] });
  assert.equal(await label({}), "Continue on another computer…");
  assert.equal(await label({ machine_id: "laptop" }), "Continue on this computer…");
  assert.equal(await label({ private: true }), "none");
  const machine = (id, mine) => ({ id, name: id, enabled: true, connection: { kind: "openprogram" }, kind: "openprogram", mine });
  useMachines.setState({ items: [machine("laptop", false)] });
  assert.equal(await label({}), "none", "connected with this computer only");
  useMachines.setState({ items: [machine("laptop", false), machine("mini", true)] });
  assert.equal(await label({}), "Continue on another computer…");
  assert.equal(await label({ machine_id: "laptop" }), "none");
  assert.equal(await label({ machine_id: "mini" }), "Continue on this computer…");
});
