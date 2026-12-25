// Comparing models: what is chosen, what a message carries, and what becomes of the replies.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { installLoader, STUBS } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

const passthrough = "import { createElement as h } from 'react';";
installLoader({
  stubs: { "@/lib/i18n": STUBS.i18n },
  replace: {
    "/lib/net/ws/ws-request.ts": "export const wsRequest = (...args) => globalThis.__ask(...args);",
    "/lib/format-utils/toast.ts": "export const showToast = (text) => { (globalThis.__toasts ??= []).push(text); };",
    "/lib/runtime-bridge/session/conversations.ts": "export const onBranchCheckedOut = (frame) => { globalThis.__checkedOut = frame; };",
    "/components/ui/dropdown-menu.tsx": [
      passthrough,
      "export const DropdownMenu = ({ children }) => h('div', null, children);",
      "export const DropdownMenuTrigger = ({ children }) => children;",
      "export const DropdownMenuContent = ({ children }) => h('div', null, children);",
      "export const DropdownMenuItem = ({ children, onSelect }) => h('button', { 'data-item': '', onClick: onSelect }, children);",
    ].join("\n"),
    "/components/agents/model-picker.tsx": "export const useAgentModels = () => ({ models: [{ provider: 'lab', id: 'one', name: 'One' }, { provider: 'lab', id: 'three', name: 'Three' }] });",
    "/components/chat/messages/cards/sub-agent-transcript.tsx": "export const useBranchRows = (session, key) => { (globalThis.__read ??= new Set()).add(key); return false; };",
    "/components/chat/messages/list/rows/message-rows.tsx": `${passthrough} export const MessageRow = ({ id }) => h('p', { 'data-row': id });`,
  },
});
installDom();
const { createElement: h, act } = await import("react");
const compare = await import("../../../lib/chat/compare/compare-models.ts");
const { comparisonShown, wentOn } = await import("../../../lib/chat/compare/shown.ts");
const { ComparisonColumns } = await import("../../../components/chat/compare/comparison-columns.tsx");
const { useSessionStore } = await import("../../../lib/session-store/index.ts");
const { useCompare } = compare;
const settle = () => new Promise((resolve) => setTimeout(resolve, 0));

const model = (name, fields = {}) => ({
  model: `lab/${name}`, name: name[0].toUpperCase() + name.slice(1), provider: "lab", provider_label: "Lab", vision: true, thinking_levels: [],
  default_effort: null, price_in: 1, price_out: 10, included: false, ready: true, ...fields,
});
const OPTIONS = {
  ok: true, context_tokens: 100_000, reply_tokens: 1000, tools: "none", columns: [{ model: "lab/one" }, { model: "lab/two", effort: "low" }],
  models: [model("one"), model("two", { thinking_levels: ["low", "high"], default_effort: "low", vision: false }), model("three", { price_in: null, price_out: null })],
};
const setup = () => useCompare.getState().setups.s;

test("the choice starts with the Worker's, is changed, and says what keeps it from being sent", async () => {
  globalThis.__ask = async () => null;
  compare.openCompare("s");
  await settle();
  assert.match(setup().error, /could not be read/);
  globalThis.__ask = async () => OPTIONS;
  compare.reloadCompareOptions("s");
  await settle();
  assert.deepEqual(compare.chosenComparison("s"), { columns: OPTIONS.columns, tools: "none" });
  assert.equal(compare.compareProblem(setup(), false), null);
  assert.match(compare.compareProblem(setup(), true), /Two reads no pictures/);
  assert.equal(compare.comparisonReady("s", true), false);
  assert.match(globalThis.__toasts.at(-1), /Two reads no pictures/);

  compare.addCompareColumn("s");
  assert.deepEqual(setup().request.columns[2], { model: "lab/three" });
  // Every model is there: the next one is another effort.
  compare.addCompareColumn("s");
  assert.deepEqual(setup().request.columns[3], { model: "lab/two", effort: "high" });
  compare.addCompareColumn("s");
  assert.equal(setup().request.columns.length, 4);
  compare.setCompareColumn("s", 3, "lab/two", "low");
  assert.match(compare.compareProblem(setup(), false), /chosen twice/);
  compare.removeCompareColumn("s", 3);
  compare.setCompareTools("s", "read_only");
  assert.equal(compare.chosenComparison("s").tools, "read_only");
  // An effort the new model does not have gives way to its own.
  assert.deepEqual(compare.columnFor(OPTIONS.models, "lab/one", "high"), { model: "lab/one" });
  // A second opening keeps the choice when the command has a message.
  compare.toggleCompare("s", true);
  assert.ok(setup());
  compare.toggleCompare("s");
  assert.equal(setup(), undefined);
  assert.equal(compare.chosenComparison("s"), undefined);
});

test("the estimate counts what is charged and names the rest", () => {
  const columns = [{ model: "lab/one" }, { model: "lab/three" }];
  const estimate = compare.estimateComparison(OPTIONS, columns, "a".repeat(4000));
  assert.equal(estimate.usd.toFixed(3), "0.111");
  assert.equal(compare.estimateText(estimate, (en) => en), "About $0.111 · 1 without a known price");
  assert.equal(compare.roughTokens("比较模型比较"), 4);
  assert.deepEqual([0, 0.00001, 0.0012, 0.25, 3].map(compare.formatUsd), ["$0", "<$0.0001", "$0.0012", "$0.250", "$3.00"]);
});

test("one enabled model, a missing sign-in and files without tools are said before sending", () => {
  const one = [model("one")];
  assert.equal(compare.nextColumn(one, [{ model: "lab/one" }]), null);
  assert.match(compare.compareProblem({ request: { columns: [{ model: "lab/one" }], tools: "none" }, options: { ...OPTIONS, models: one } }, false), /Only one model is enabled/);
  // The same model with two efforts can be compared.
  assert.deepEqual(compare.nextColumn([OPTIONS.models[1]], [{ model: "lab/two", effort: "low" }]), { model: "lab/two", effort: "high" });
  // A model that can answer comes before one that is not connected.
  assert.equal(compare.nextColumn([model("a", { ready: false }), model("b")], []).model, "lab/b");
  const en = (text) => text;
  assert.match(compare.filesNote("none", "read @src/app.ts", 0, en), /only the names/);
  assert.match(compare.filesNote("none", "read it", 1, en), /only the names/);
  assert.equal(compare.filesNote("none", "mail a@b.c", 0, en), null);
  assert.equal(compare.filesNote("read_only", "read @src/app.ts", 1, en), null);
  const cost = (pictures) => compare.estimateComparison(OPTIONS, [{ model: "lab/one" }], "", pictures).usd;
  assert.equal((cost(2) - cost(0)).toFixed(4), "0.0032");
});

const asked = (fields = {}) => ({ id: "m1", role: "user", content: "Which?", rowKind: "user", compare: { id: "m1", columns: OPTIONS.columns }, ...fields });

test("the columns stand until a reply is taken over or the conversation goes on", () => {
  const store = (order) => ({ messageOrder: { s: order }, rowsByView: { s: { m1: asked(), a1: { role: "assistant" }, m2: { role: "user" }, st: { role: "user", steering: true } } } });
  assert.equal(wentOn(store(["m1", "a1", "st"]), "s", "m1"), false);
  assert.equal(comparisonShown(store(["m1", "a1"]), "s", asked(), null, undefined), true);
  assert.equal(comparisonShown(store(["m1", "a1", "m2"]), "s", asked(), null, undefined), false);
  assert.equal(comparisonShown(store(["m1", "a1"]), "s", asked(), 0, undefined), false);
  assert.equal(comparisonShown(store(["m1", "a1", "m2"]), "s", asked(), 0, true), true);
  // The message of another column, whose branch was selected.
  assert.equal(comparisonShown(store(["m9"]), "s", { ...asked(), id: "m9", compare: { id: "m1" } }, undefined, undefined), false);
  assert.equal(comparisonShown(store(["m1"]), "s", asked({ compare: undefined }), null, true), false);
  // Once they are read its columns stand as well: the reply was asked for again there.
  assert.equal(comparisonShown(store(["m9"]), "s", { ...asked(), id: "m9", compare: { id: "m1" } }, null, undefined), true);
  assert.equal(compare.takenOf({ states: {} }, { id: "m1" }), undefined);
  assert.equal(compare.takenOf({ states: { m1: { comparison: {} } } }, { id: "m1", taken: 1 }), null);
  // The note that continues a reply after a restart is not a message of the person.
  const restarted = store(["m1", "a1", "r1", "a2"]);
  restarted.rowsByView.s.r1 = { role: "user", trigger: "restart" };
  assert.equal(wentOn(restarted, "s", "m1"), false);
});

test("each column shows its reply, facts and actions", async () => {
  const column = (name, fields = {}) => ({
    model: `lab/${name}`, name: name[0].toUpperCase() + name.slice(1), msg_id: `m-${name}`, reply_id: `m-${name}_reply`, status: "done", started_at: 100, finished_at: 112,
    tokens: { input: 1200, output: 80 }, cost_usd: 0.002, included: false, reads_pictures: true, ...fields,
  });
  let comparison = { id: "m1", tools: "none", pictures: false, taken: null, columns: [
    column("one", { msg_id: "m1", reply_id: "m1_reply" }),
    column("two", { effort: "low", status: "running", finished_at: null, started_at: Date.now() / 1000 - 5, tokens: undefined, cost_usd: undefined }),
    column("three", { status: "not_started", msg_id: null, reply_id: undefined, started_at: null, finished_at: null, tokens: undefined }),
  ] };
  const calls = [];
  let fails = true;
  globalThis.__ask = async (action, payload) => {
    calls.push([action, payload]);
    if (action === "compare_state") return fails ? null : { ok: true, comparison };
    if (action === "compare_take") return { ok: true, active_branch_id: "b2", head_id: "m-two_reply" };
    return action === "compare_retry" ? { ok: false, code: "run_active", error: "x" } : { ok: true };
  };
  useSessionStore.setState({ wsStatus: "open", messageOrder: { s: ["m1", "m1_reply"] }, rowsByView: { s: { m1: asked(), m1_reply: { id: "m1_reply", role: "assistant", content: "First.", status: "done", calledBy: "m1" } } } });
  const view = await render(h(ComparisonColumns, { msg: asked(), sessionId: "s" }));
  await act(settle);
  const labelled = (word) => [...view.container.querySelectorAll("button")].filter((button) => button.textContent.includes(word));
  const click = (button) => act(async () => { button.click(); await settle(); });
  assert.match(view.container.textContent, /could not be read/);
  fails = false;
  await click(labelled("Try again")[0]);

  const columns = [...view.container.querySelectorAll("article")];
  assert.equal(columns.length, 3);
  assert.match(view.container.textContent, /1 of 3 models are answering.*no tools/);
  assert.match(columns[0].textContent, /One12s · 1\.2k in, 80 out · \$0\.0020/);
  assert.ok(columns[0].querySelector('[data-row="m1_reply"]'), "drawn from the conversation's own rows");
  assert.deepEqual([...globalThis.__read], ["m-two_reply"], "another branch is read by its reply");
  assert.match(columns[2].textContent, /Not started.*before this model was asked/);
  assert.equal(columns[2].textContent.includes("Continue with"), false);

  await click([...columns[1].querySelectorAll("button")].find((button) => button.textContent === "Stop"));
  assert.deepEqual(calls.at(-1), ["compare_stop", { session_id: "s", message_id: "m1", column: 1 }]);
  await click(labelled("Stop all")[0]);
  assert.deepEqual(calls.at(-1), ["compare_stop", { session_id: "s", message_id: "m1" }]);
  // A model that is compared already is not offered as another one.
  assert.deepEqual([...columns[0].querySelectorAll("[data-item]")].map((item) => item.textContent), ["Ask One again"]);
  await click(columns[0].querySelector("[data-item]"));
  assert.match(globalThis.__toasts.at(-1), /still answering/);

  await click([...columns[1].querySelectorAll("button")].find((button) => button.textContent.includes("Continue with")));
  assert.deepEqual(calls.at(-1), ["compare_take", { session_id: "s", message_id: "m1", column: 1 }]);
  assert.deepEqual(globalThis.__checkedOut, { ok: true, session_id: "s", head_msg_id: "m-two_reply", active_branch_id: "b2" });

  // Another window took it over: the row says so, and one line stands for the columns.
  comparison = { ...comparison, taken: 0 };
  await act(async () => { compare.onComparisonChanged({ session_id: "s", id: "m1" }); await settle(); await settle(); });
  assert.equal(view.container.querySelectorAll("article").length, 0);
  await click(labelled("Show all replies")[0]);
  assert.equal(view.container.querySelectorAll("article").length, 3);
  assert.match(view.container.textContent, /Going on from here/);
  compare.forgetComparisons("s");
  assert.equal(useCompare.getState().states.m1, undefined);
  await view.unmount();
});

test("a reply asked for again is followed, and a column without a reply says why", async () => {
  const column = (fields) => ({ model: "lab/one", name: "One", msg_id: null, status: "running", included: false, reads_pictures: true, ...fields });
  const comparison = { id: "m1", tools: "none", pictures: false, taken: null, columns: [
    column({ msg_id: "m1", reply_id: "m1_reply", status: "done" }), column({}), column({ status: "gone", msg_id: "x" }), column({ status: "stopped" }),
  ] };
  const reads = [];
  globalThis.__checkedOut = undefined;
  globalThis.__ask = async (action, payload) => {
    if (action === "compare_state") { reads.push(payload); return { ok: true, comparison }; }
    return payload.column ? { ok: true, message_id: "n" } : { ok: true, message_id: "n", active_branch_id: "b9", head_id: "n" };
  };
  const timers = [];
  const { setInterval: real } = globalThis;
  globalThis.setInterval = (run, wait) => { timers.push([run, wait]); return 0; };
  const view = await render(h(ComparisonColumns, { msg: asked(), sessionId: "s" }));
  await act(settle);
  globalThis.setInterval = real;
  const texts = [...view.container.querySelectorAll("article")].map((item) => item.textContent);
  assert.match(texts[1], /Waiting for the reply/);
  assert.match(texts[2], /Not in this conversation.*was deleted/);
  assert.match(texts[3], /Stopped.*before this model wrote/);
  assert.equal(texts[1].includes("Continue with"), false);
  // While one answers its state is read again, folded or not.
  const [again] = timers.filter(([, wait]) => wait === 5000);
  const before = reads.length;
  await act(async () => { again[0](); await settle(); });
  assert.equal(reads.length, before + 1);
  await compare.retryColumn("s", "m1", 1);
  assert.equal(globalThis.__checkedOut, undefined);
  await compare.retryColumn("s", "m1", 0);
  assert.equal(globalThis.__checkedOut.active_branch_id, "b9");
  compare.forgetComparisons("s");
  await view.unmount();
});

test("the composer's Stop reaches every model of the last message", async () => {
  const calls = [];
  globalThis.__ask = async (action, payload) => { calls.push([action, payload]); return { ok: true }; };
  compare.stopComparisonOf("s");
  useSessionStore.setState({ messageOrder: { s: ["m1", "m2"] }, rowsByView: { s: { m1: asked(), m2: { id: "m2", role: "user" } } } });
  compare.stopComparisonOf("s");
  assert.deepEqual(calls, [["compare_stop", { session_id: "s", message_id: "m1" }]]);
});

test("the shortcut, the command, the menu, the card and the columns are wired", () => {
  const read = (path) => readFileSync(new URL(`../../../${path}`, import.meta.url), "utf8");
  const table = JSON.parse(readFileSync(new URL("../../../../../openprogram/state/user/keybinding_actions.json", import.meta.url), "utf8"));
  assert.deepEqual(table.actions.find((action) => action.id === "chat.compareModels")?.keys, ["mod+shift+m"]);
  assert.match(read("components/chat/composer/slash/slash-commands.ts"), /name: "\/compare"/);
  assert.match(read("components/chat/composer/composer-cards.tsx"), /<CompareSetupCard /);
  assert.match(read("components/chat/composer/controls/controls-cluster.tsx"), /toggleCompare|openCompare/);
  assert.match(read("components/chat/composer/controls/phone-composer-bar.tsx"), /ompare/);
  const rows = read("components/chat/messages/list/rows/message-rows.tsx");
  assert.match(rows, /<ComparisonColumns /);
  assert.match(rows, /useDrawnAsColumn/);
});
